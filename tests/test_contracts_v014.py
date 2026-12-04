"""v0.14 contract step, offline (C0 - C6).

Old tests changed by the C0 / C1 step (each pinned a v0.13 behaviour that v0.14 changes on purpose):

* tests/test_router.py ``CASES`` (the line under 「v0.14: YouTube is a platform」): the YouTube watch link was pinned as
  unsupported (``Platform.UNKNOWN``); it is ``Platform.YOUTUBE`` / ``SINGLE`` / ident ``dQw4w9WgXcQ`` now.
* tests/test_contracts_v012.py ``GOLDEN``: the same link's key was its own lower-cased text (an unknown link); it is
  ``youtube:single:dQw4w9WgXcQ`` now - YouTube keys keep the case of video, channel and list ids.  And
  ``test_every_router_test_link_keeps_its_v011_key_unless_it_names_a_bili_list`` skips YouTube links: v0.11 had no
  key for them (its ``v011_sub_key`` lower-cases every ident, which would merge two different videos).
* tests/test_xhs_settings.py ``test_worker_unsupported_message_lists_xiaohongshu``: the unknown-link message ended
  with 「TikTok / 小红书」; 「 / YouTube / 磁力链接」 follow now (the whole text: tests/test_route_table_v014.py and
  the worker pin of tests/test_v014_pins.py), so the test looks for 「TikTok / 小红书 / 」.
* tests/test_behaviour_diff.py: only the example reference in its docstring / skip reason (64574b0).

Old tests changed by the C4 / C5 / C6 step (YouTube joined ``settings.PLATFORMS``; the login / cookie code walks
``settings.LOGIN_PLATFORMS``, which has no YouTube):

* tests/test_xhs_gui.py ``test_settings_dialog_rows_and_save``: the Cookie table of 设置 (``dlg.ck``) has
  ``len(LOGIN_PLATFORMS)`` rows now, the 并发 / 网络 / 画质 tables ``len(PLATFORMS)`` (YouTube is their 9th row);
  ``test_cookie_status_and_login_manager_rows``: Cookie 状态 and 登录管理 have ``len(LOGIN_PLATFORMS)`` rows;
  ``test_health_dialog_row``: 平台状态 has a row per probed platform (``probe_urls.PLATFORMS``; YouTube's probe is
  G1's), no longer one per ``settings.PLATFORMS``.
* tests/test_cookie_status.py ``test_cookie_dialog_offscreen`` (the table's rows) and
  ``test_status_none_browser_and_file_sources`` (``all_cookie_status`` gives the platforms with a login).
* tests/test_xhs_settings.py ``test_registered_everywhere``: ``PLATFORMS`` is the 8 rows of v0.13 then YouTube,
  ``DEFAULT_LIMITS`` has ``bt`` too (同时下载的种子数), and every platform but YouTube has a probe (YouTube's is
  G1's); ``test_cookie_status_web_session`` (``all_cookie_status``) and ``test_login_helper_tables_in_step`` (the login
  helper's tables cover ``LOGIN_PLATFORMS``).
* tests/test_v012_e2e_sites.py ``child_main`` and tests/test_v013_e2e_sched_sites.py ``child_main`` (the e2e worker
  harness reads the spec itself, then runs ``omnigrab --worker``): they hand the spec on through fd 0 as well
  (``hand_on_spec``), because the v0.14 worker reads it with ``os.read`` on fd 0, never ``sys.stdin``; the older trees
  of the upgrade tests still get it as ``sys.stdin``.

Old tests changed by the C2 / C3 step: none (the gate against 64574b0 - disk, marker, finish - shows no difference, and
the scheduler / worker / disk suites pass as they are).

What this file pins (the route table itself is tests/test_route_table_v014.py; what must stay as in v0.13 is
tests/test_v014_pins.py, run against 64574b0):

* C0: ``OG_BT_LOOPBACK=1`` in the session and in every child process; the skip markers of tests/native_deps.py;
  the gate's reference.
* C1 platforms: ``Platform.YOUTUBE`` / ``Platform.BT`` and their labels, ``LONG_PLATFORMS``, ``LIBRARY_PLATFORMS``,
  ``BT_FOLDER``, ``platform_folder_of``.
* C1 core/torrent_meta.py: bounded strict bencode, parse_magnet, read_torrent (v1 / v2 / hybrid, hashes over the
  info dict's own bytes), magnet_uri, store_torrent, load_state / save_state, the safe_layout stub.
* C1 engines/yt_compat.py merged into gdl_compat (the updater's import test refuses a yt-dlp without one name / text).
* C5: ``og_id`` / ``real_id`` and ``YT_OUTNAME``, ``_post_token`` with '~', YouTube in ``accounts.ID_PLATFORMS``,
  the platform folders of relocate / userdata / library_dialog (also with the download dir below a folder named
  youtube), the library and 清理 never looking into <下载目录>\\bt, the indexer never getting a BT task's files, the
  YouTube cache folders.
* C4: the settings (platform tables, the new keys' defaults, every bad value -> default + a note, save / load, a
  v0.13 settings.json, and v0.13 itself - the 64574b0 archive in a child - reading a v0.14 one and back), the
  ``TaskOptions.bt`` / ``.yt`` round trips both ways (an old-platform task's tasks.json entry is v0.13's own),
  ``_refresh_spec`` for BT (the pinned root survives bt_dir / 下载目录 changes and a v0.13 run; a torrent that never
  started takes the new root) and YouTube, ``LOGIN_PLATFORMS`` everywhere (no login table, button, menu entry or login
  window for YouTube), ``cookie_spec`` / ``proxy_for`` of youtube and bt.
* C5 (the rest): the BT layout of core/torrent_meta.py, the library / 一键恢复 / 清理 skipping a custom bt_dir and the
  pinned roots besides <下载目录>\\bt (a BT folder above the download dir shuts none of its files out of 清理).
* C6: the registry and the stubs' 「这个功能还在开发」, a real ``--worker`` reading its spec with ``os.read`` (no EOF
  needed), js_runtime (no process), bt_session's loopback rule (also in a child of the suite without the switch),
  bt_storage, ``MediaDownloader.fetch(refresh=None)``, the YouTube / BT colours.
* C2: ``Emitter.transfer`` (its fields, at most one event a second, a new state at once, a heartbeat while nothing
  changes), ``done(stopped=True)``, ``rate_cut(wait=)`` / ``rate_wait`` (and the scheduler's cooldown from them),
  ``Control`` / ``StopRequested``; the ``TaskState.xfer_*`` fields (never the message), ``bytes_done`` by ``got``'s
  increments, the folder from the transfer, ``progress()`` by bytes, ``display_progress()``, ``current_speed()`` /
  ``total_speed()`` / ``total_up_speed()``, the ``xfer`` snapshot in tasks.json both ways (v0.13 - the 64574b0 archive
  in a child - reads it and drops it).
* C3: the control channel (``feed_spec`` keeps a long task's stdin open, ``send_control``, ``start_control`` with
  ``os.read``), the real ``--worker`` with the fake long engine (tests/fake_long_engine.py, ``OG_TEST_LONG_ENGINE``)
  stopping on request with exit code 0 and no 「Fatal Python error」 - also with the frozen exe's stdio
  (``_ensure_stdio``) -, the real Emitter -> real ``Scheduler._run`` round trip (transfer, 暂停 / 继续 / 取消 /
  退出 / restart for a running, queued and paused task) behind real pipes, a restarted task going before the queue,
  the stop note kept while the worker saves, the stop line after the spec of a task starting at the exit, the
  ``BT_STOP_GRACE`` kill, the watchdog (a heartbeating BT task lives, a silent one is killed, a stopping one is left to
  its grace), the BT slots outside ``max_tasks`` (6 web + 2 BT, also with the torrents queued first), BT
  failures never in 「平台多次失败」 / the extractor update / a cooldown, the full-disk strikes / DONE text / lost
  worker rules, YouTube / BT never NEED_LOGIN / NEED_VERIFY (worker and scheduler), ``NET_PROBE_HOSTS``.
"""
from __future__ import annotations

import ast
import hashlib
import importlib.metadata
import inspect
import io
import json
import os
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

import pytest

import native_deps
from cozone.core import cleanup as CL
from cozone.core import errors as ER
from cozone.core import events as EV
from cozone.core import relocate, userdata
from cozone.core import scheduler as S
from cozone.core import settings as SET
from cozone.core import task_state as TS
from cozone.core import torrent_meta as TM
from cozone.core import worker as WK
from cozone.core import worker_proc as WP
from cozone.core.bt_policy import BT_REMOVED_MESSAGE
from cozone.core.errors import IN_DEVELOPMENT, ErrorKind, PermanentError
from cozone.core.events import Emitter, parse_line
from cozone.core.library import Library, parse_stem
from cozone.core.models import (BT_FOLDER, BT_KEPT, BT_LIMIT_KEYS, LIBRARY_PLATFORMS, LONG_PLATFORMS,
                                  PLATFORM_LABELS, Platform, TaskOptions, TaskSpec, platform_folder_of)
from cozone.core.task_state import TaskState
from cozone.engines import accounts, base, common, gdl_compat, yt_compat

ROOT = Path(__file__).resolve().parent.parent
MAGNET = "magnet:?xt=urn:btih:" + "c12fe1c06bba254a9dc9f519b335aa7c1367a88a" + "&dn=show"
IDENT = "c12fe1c06bba254a9dc9f519b335aa7c1367a88a"


@pytest.fixture(autouse=True)
def _bt_gate_closed():
    """v0.44: the BT assertions of this file pin the retirement (gate-closed) behaviour; the default gate is open
    now, so every test here closes it explicitly (the gate only affects BT, never the web contracts)."""
    from cozone.core import bt_policy

    bt_policy.override_bt_enabled(False)
    yield
    bt_policy.override_bt_enabled(None)


# ====================================================================== C0
def test_bt_loopback_switch_reaches_every_child(child_env):
    assert os.environ.get("OG_BT_LOOPBACK") == "1"
    p = subprocess.run([sys.executable, "-c", "import os; print(os.environ.get('OG_BT_LOOPBACK'))"],
                       env=child_env(), capture_output=True, timeout=60)
    assert p.stdout.decode().strip() == "1"


def test_native_dep_markers():
    for mark in (native_deps.requires_libtorrent, native_deps.requires_deno_ejs):
        assert mark.name == "skipif" and mark.kwargs["reason"]
    exe = native_deps.deno_exe()
    assert exe is None or (exe.is_file() and exe.name.lower().startswith("deno"))
    assert native_deps.has_module("json") and not native_deps.has_module("og_no_such_module")


def test_the_gate_compares_with_v0130():
    import importlib.util

    spec = importlib.util.spec_from_file_location("behaviour_diff_c014",
                                                  Path(__file__).parent / "tools" / "behaviour_diff.py")
    bd = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = bd
    spec.loader.exec_module(bd)
    # (v0.16 moved RELEASE_REF to 6c76890; the v0.14 round's reference stays reachable as V013_REF)
    assert bd.V013_REF == "64574b0" and "64574b0" in bd.__doc__ and "--ref 69745f2" not in bd.__doc__


# ====================================================================== C1 platforms
def test_new_platforms_and_platform_folders():
    assert (Platform.YOUTUBE.value, Platform.BT.value) == ("youtube", "bt")
    # (v0.26.2: built-in BT download retired; the platform stays for read-only historical records)
    assert PLATFORM_LABELS[Platform.YOUTUBE] == "YouTube" and PLATFORM_LABELS[Platform.BT] == "BT / 磁力"
    assert LONG_PLATFORMS == ("bt",) and BT_FOLDER == "bt"
    from tests.test_contracts_v017_platforms import declared_append    # (v0.17: only the new platforms' folders follow)

    declared_append(("instagram", "x", "threads", "weibo", "bilibili", "douyin", "tiktok", "xiaohongshu", "youtube"),
                    LIBRARY_PLATFORMS)
    assert relocate.PLATFORMS == LIBRARY_PLATFORMS and userdata.PLATFORM_DIRS == frozenset(LIBRARY_PLATFORMS)


@pytest.mark.parametrize("parts,want", [
    (["D:", "dl", "x", "nasa"], "x"),
    (["D:", "dl", "x", "youtube"], "x"),                    # X's author 「youtube」
    (["D:", "dl", "x", "youtube", "sub"], "x"),
    (["D:", "dl", "bilibili", "bt", "sub"], "bilibili"),    # B站's author 「bt」
    (["D:", "dl", "youtube", "chan"], "youtube"),
    (["D:", "dl", "youtube", "chan", "list"], "youtube"),
    (["D:", "dl", "youtube"], "youtube"),                   # (what holds the channel folder 「x」)
    (["D:", "dl", "youtube", "x"], "x"),                    # (inside it: as v0.13, the nearest of the 8 wins)
    (["D:", "dl", "bt", "show"], ""),
    (["D:", "dl", "BT", "x", "y"], "x"),
    (["D:", "dl", "Bilibili", "UP"], "bilibili"),
    (["D:", "dl"], ""),
    ([], ""),
])
def test_platform_folder_of(parts, want):
    assert platform_folder_of(parts) == want


# ====================================================================== C1 torrent_meta
def test_bencode_round_trip_and_sorted_keys():
    obj = {"z": 1, "a": [b"x", "ü", -3, 0, {"k": b""}], b"m": {}}
    data = TM.bencode(obj)
    assert data == b"d1:al1:x2:\xc3\xbci-3ei0ed1:k0:ee1:mde1:zi1ee"
    assert TM.bdecode(data) == {b"a": [b"x", "ü".encode(), -3, 0, {b"k": b""}], b"m": {}, b"z": 1}


@pytest.mark.parametrize("bad", [b"i03e", b"i-0e", b"ie", b"i-e", b"i1", b"03:abc", b"4:abc", b"d1:ai1e1:ai2ee",
                                 b"di1ei2ee", b"l", b"i1ei2e", b"x", b"", b"d1:a" + b"l" * 200 + b"e" * 200 + b"e"])
def test_bdecode_is_strict_and_bounded(bad):
    with pytest.raises(TM.BencodeError):
        TM.bdecode(bad)


def test_bdecode_refuses_more_than_10_mb():
    with pytest.raises(TM.BencodeError):
        TM.bdecode(b"0:" + b" " * TM.MAX_TORRENT)
    with pytest.raises(TypeError):
        TM.bencode(True)


def test_parse_magnet_fields():
    h = "c12fe1c06bba254a9dc9f519b335aa7c1367a88a"
    m = TM.parse_magnet(f"magnet:?xt=urn:btih:{h.upper()}&dn=Ubuntu+24.04%20%E6%A1%8C%E9%9D%A2&tr=udp%3A%2F%2Fa%3A1"
                        f"&tr=udp://a:1&tr.1=http://b/announce&ws=https%3A%2F%2Fc%2Ff&x.pe=10.0.0.2:6881&so=0,2,4-6,x,9-8")
    assert (m.btih, m.btmh, m.ident, m.name) == (h, "", h, "Ubuntu 24.04 桌面")
    assert m.trackers == ["udp://a:1", "http://b/announce"] and m.web_seeds == ["https://c/f"]
    assert m.peers == ["10.0.0.2:6881"] and m.select_only == [0, 2, 4, 5, 6]
    mh = "1220" + "ab" * 32
    both = TM.parse_magnet(f"magnet:?xt=urn:btmh:{mh}&xt=urn:btih:{h}")
    assert (both.btih, both.btmh, both.ident) == (h, mh, h)
    assert TM.parse_magnet(f"magnet:?xt=urn:btmh:{mh}").ident == "m" + "ab" * 32
    assert TM.parse_magnet("magnet:?xt=urn:btih:xyz&dn=a").ident == ""
    with pytest.raises(ValueError):
        TM.parse_magnet("https://example.com/?xt=urn:btih:" + h)
    assert TM.is_ident(h) and TM.is_ident("m" + "ab" * 32) and not TM.is_ident(h.upper()) and not TM.is_ident("../x")


def _pieces(n: int = 1) -> bytes:
    return b"\x01" * 20 * n


def _v1_single(name=b"a.iso", length=5) -> dict:
    return {b"announce": b"http://t.example/announce", b"info": {b"name": name, b"piece length": 16384,
                                                                 b"length": length, b"pieces": _pieces()}}


def _v1_multi() -> dict:
    return {b"announce-list": [[b"udp://a:1", b"udp://b:2"], [b"udp://a:1"]], b"url-list": b"https://ws.example/",
            b"info": {b"name": "合集".encode(), b"piece length": 16384, b"private": 1, b"pieces": _pieces(2),
                      b"files": [{b"length": 3, b"path": [b"d", b"a.mkv"]},
                                 {b"length": 16381, b"path": [b".pad", b"16381"], b"attr": b"p"},
                                 {b"length": 7, b"path": [b"b.srt"], b"attr": b"x"}]}}


def _v2_tree(multi: bool) -> dict:
    leaf = lambda n: {b"": {b"length": n, b"pieces root": b"\x02" * 32}}        # noqa: E731
    tree = {b"d": {b"a.mkv": leaf(3)}, b"b.srt": leaf(7)} if multi else {b"one.mp4": leaf(9)}
    return {b"info": {b"name": b"show" if multi else b"one.mp4", b"piece length": 16384, b"meta version": 2,
                      b"file tree": tree}, b"piece layers": {}}


def _info_bytes(t: dict) -> bytes:
    return TM.bencode(t[b"info"])


def test_read_torrent_v1_single_and_multi():
    t = _v1_single()
    info = TM.read_torrent(TM.bencode(t))
    assert (info.name, info.total, info.piece_length, info.private, info.version) == ("a.iso", 5, 16384, False, "v1")
    assert [(f.path, f.size) for f in info.files] == [(("a.iso",), 5)]
    assert info.btih == hashlib.sha1(_info_bytes(t)).hexdigest() == info.ident and info.btmh == ""
    assert info.trackers == ["http://t.example/announce"]
    m = TM.read_torrent(TM.bencode(_v1_multi()))
    assert [(f.path, f.size, f.attr, f.pad) for f in m.files] == [
        (("合集", "d", "a.mkv"), 3, "", False), (("合集", ".pad", "16381"), 16381, "p", True),
        (("合集", "b.srt"), 7, "x", False)]
    assert m.total == 10 and m.private and m.trackers == ["udp://a:1", "udp://b:2"]
    assert m.web_seeds == ["https://ws.example/"]


def test_read_torrent_v2_and_hybrid():
    t = _v2_tree(True)
    v2 = TM.read_torrent(TM.bencode(t))
    assert v2.version == "v2" and v2.btih == "" and v2.btmh == "1220" + hashlib.sha256(_info_bytes(t)).hexdigest()
    assert v2.ident == "m" + v2.btmh[4:]
    assert [(f.path, f.size) for f in v2.files] == [(("show", "b.srt"), 7), (("show", "d", "a.mkv"), 3)]
    one = TM.read_torrent(TM.bencode(_v2_tree(False)))
    assert [(f.path, f.size) for f in one.files] == [(("one.mp4",), 9)] and one.total == 9
    hy = _v1_multi()
    hy[b"info"].update({b"meta version": 2, b"file tree": _v2_tree(True)[b"info"][b"file tree"]})
    h = TM.read_torrent(TM.bencode(hy))
    raw = _info_bytes(hy)
    assert h.version == "hybrid" and h.ident == h.btih == hashlib.sha1(raw).hexdigest()
    assert h.btmh == "1220" + hashlib.sha256(raw).hexdigest()
    assert len(h.files) == 3                                        # (the v1 list, its pad file included)


def test_read_torrent_hashes_the_info_bytes_as_they_are():
    """Unsorted keys inside info: the hash is over the file's own bytes, not over a re-encoding."""
    raw_info = b"d6:lengthi5e4:name5:a.iso12:piece lengthi16384e6:pieces20:" + _pieces() + b"e"
    unsorted = b"d4:infod4:name5:a.iso6:lengthi5e12:piece lengthi16384e6:pieces20:" + _pieces() + b"ee"
    assert TM.read_torrent(b"d4:info" + raw_info + b"e").btih == hashlib.sha1(raw_info).hexdigest()
    info = TM.read_torrent(unsorted)
    assert info.btih == hashlib.sha1(unsorted[7:-1]).hexdigest() != hashlib.sha1(raw_info).hexdigest()


def test_read_torrent_names_in_the_torrents_encoding():
    t = _v1_single(name="中文名.mp4".encode("gbk"))
    t[b"encoding"] = b"GBK"
    assert TM.read_torrent(TM.bencode(t)).name == "中文名.mp4"
    t2 = _v1_single(name="中文名.mp4".encode("gbk"))
    t2[b"info"][b"name.utf-8"] = "正确.mp4".encode()
    assert TM.read_torrent(TM.bencode(t2)).name == "正确.mp4"


@pytest.mark.parametrize("data", [b"not bencode", TM.bencode([1, 2]), TM.bencode({b"info": b"x"}),
                                  TM.bencode({b"info": {b"name": b"a", b"piece length": 0, b"length": 1,
                                                        b"pieces": _pieces()}}),
                                  TM.bencode({b"info": {b"name": b"a", b"piece length": 16384, b"length": -1,
                                                        b"pieces": _pieces()}}),
                                  TM.bencode({b"info": {b"name": b"a", b"piece length": 16384, b"length": 1,
                                                        b"pieces": b"x" * 19}}),
                                  TM.bencode({b"info": {b"name": b"a", b"piece length": 16384}})])
def test_read_torrent_refuses_junk_in_chinese(data):
    with pytest.raises(TM.TorrentError) as e:
        TM.read_torrent(data)
    assert str(e.value).startswith(TM.NOT_TORRENT)


def test_read_torrent_refuses_a_big_file_unread(og_tmp):
    big = og_tmp / "big.torrent"
    with open(big, "wb") as f:
        f.truncate(TM.MAX_TORRENT + 1)
    with pytest.raises(TM.TorrentError, match="10 MB"):
        TM.read_torrent(big)
    with pytest.raises(TM.TorrentError, match="无法读取"):
        TM.read_torrent(og_tmp / "missing.torrent")


def test_magnet_uri_round_trip():
    info = TM.read_torrent(TM.bencode(_v1_multi()))
    uri = TM.magnet_uri(info)
    m = TM.parse_magnet(uri)
    assert uri.startswith(f"magnet:?xt=urn:btih:{info.btih}&dn=%E5%90%88%E9%9B%86&tr=udp%3A%2F%2Fa%3A1")
    assert (m.ident, m.name, m.trackers, m.web_seeds) == (info.ident, "合集", info.trackers, info.web_seeds)
    from cozone.core.router import classify

    assert classify(uri).key() == f"bt:single:{info.ident}"


def test_store_torrent_and_state(fresh_appdata, og_tmp):
    src = og_tmp / "x.torrent"
    data = TM.bencode(_v2_tree(True))
    src.write_bytes(data)
    uri = TM.store_torrent(src)
    info = TM.read_torrent(data)
    dest = fresh_appdata / "bt" / "torrents" / f"{info.ident}.torrent"
    assert dest.read_bytes() == data and TM.torrent_path(info.ident) == dest
    assert TM.parse_magnet(uri).ident == info.ident and "xt=urn:btmh:" in uri
    src.unlink()
    assert TM.store_torrent(data) == uri                                # (same file again: nothing changes)
    with pytest.raises(TM.TorrentError):
        TM.store_torrent(b"junk")
    ident = info.ident
    assert TM.load_state(ident) == {}
    got = TM.save_state(ident, {"root": "D:\\dl\\bt", "incomplete": "D:\\dl\\bt\\.incomplete\\" + ident[:16]},
                        name="show", total=10, done=-1, uploaded=True, files=[2, 0, 2], junk="x")
    assert got == {"root": "D:\\dl\\bt", "incomplete": "D:\\dl\\bt\\.incomplete\\" + ident[:16], "name": "show",
                   "total": 10, "files": [0, 2]}
    assert TM.save_state(ident, done=4, files=None)["done"] == 4 and TM.load_state(ident)["files"] is None
    path = fresh_appdata / "bt" / "state" / f"{ident}.json"
    assert json.loads(path.read_text("utf-8"))["root"] == "D:\\dl\\bt" and not list(path.parent.glob("*.tmp"))
    path.write_text("{broken", "utf-8")
    assert TM.load_state(ident) == {}
    for bad in ("../../x", "C" * 40, ""):
        with pytest.raises(ValueError):
            TM.state_path(bad)
    assert TM.resume_path(ident).parent.name == "resume" and TM.dht_nodes_path().name == "dht_nodes.dat"


def test_safe_layout_stub_keeps_everything_below_the_root():
    t = {b"info": {b"name": b"..", b"piece length": 16384, b"pieces": _pieces(),
                   b"files": [{b"length": 1, b"path": [b"..", b"..", b"evil.exe"]},
                              {b"length": 1, b"path": [b"C:", b"a:b<c>.txt"]},
                              {b"length": 1, b"path": [b".pad", b"1"], b"attr": b"p"},
                              {b"length": 1, b"path": [b"link"], b"attr": b"l"},
                              {b"length": 1, b"path": [b"ok.mkv"]}]}}
    info = TM.read_torrent(TM.bencode(t))
    lay = TM.safe_layout(info, "D:\\dl\\bt", "D:\\dl\\bt\\.incomplete\\" + info.ident[:16])
    assert lay.problem == "" and lay.paths[2] is None and lay.paths[3] is None
    assert lay.paths[0] == os.path.join("_", "_", "_", "evil.exe")
    assert lay.paths[1] == os.path.join("_", "C_", "a_b_c_.txt") and lay.paths[4] == os.path.join("_", "ok.mkv")
    for p in lay.paths:
        assert p is None or ".." not in p.split(os.sep) and not os.path.isabs(p)


# ====================================================================== C1 yt_compat
def test_youtube_names_are_in_the_import_test_table():
    assert yt_compat.missing() == [] and gdl_compat.missing("yt_dlp") == []
    table = gdl_compat.TABLES["yt_dlp"]
    for mod, names in list(gdl_compat.YT_DLP.items()) + list(yt_compat.NAMES.items()):
        assert set(names) <= set(table[mod]), mod
    from cozone.core import updater

    assert updater.contract_missing("yt_dlp") == []


def test_a_yt_dlp_without_a_youtube_name_or_text_is_refused(monkeypatch):
    from yt_dlp.extractor import youtube

    monkeypatch.delattr(youtube.YoutubeTabBaseInfoExtractor, "_entries")
    assert gdl_compat.missing("yt_dlp") == ["yt_dlp.extractor.youtube.YoutubeTabBaseInfoExtractor._entries"]
    monkeypatch.undo()
    monkeypatch.setitem(yt_compat.TEXTS, "yt_dlp.extractor.youtube._tab", ("feed looping", "og no such text"))
    assert gdl_compat.missing("yt_dlp") == ["yt_dlp.extractor.youtube._tab: og no such text"]
    monkeypatch.setitem(yt_compat.TEXTS, "og_no_such_module", ("x",))       # (unreadable: not checked)
    assert yt_compat.missing_texts() == ["yt_dlp.extractor.youtube._tab: og no such text"]


def test_youtube_caches_live_in_the_app_dir(fresh_appdata):
    assert Path(yt_compat.ytdlp_cachedir()) == fresh_appdata / "cache" / "yt-dlp"
    env = yt_compat.deno_env()
    assert env == {"DENO_DIR": str(fresh_appdata / "cache" / "deno"), "DENO_NO_UPDATE_CHECK": "1"}
    assert Path(env["DENO_DIR"]).is_dir()


# ====================================================================== C5 ids
@pytest.mark.parametrize("vid", ["dQw4w9WgXcQ", "a_bcdEFghij", "_abcdefghij", "abcdefghij_", "a-b_c-d_e_f"])
def test_og_id_spells_underscores_as_tildes(vid):
    tok = common.og_id(vid)
    assert "_" not in tok and common.real_id(tok) == vid and len(tok) == len(vid)
    name = f"20240101_{tok}_Some title_with_underscores.mp4"
    assert parse_stem(os.path.splitext(name)[0]) == ("20240101", tok)          # one work, the whole id
    assert base.deleted_work_key(name) == f"20240101_{tok}".casefold()
    assert common._post_token(tok) == tok
    assert common.YT_OUTNAME == "%(og_date)s_%(og_id)s_%(title).60B.%(ext)s"


def test_a_given_up_youtube_video_is_found_by_its_og_id(og_tmp):
    """A marker that gave up on a video names its og_id; the video's file being there settles it."""
    tok = common.og_id("a_bcdEFghij")
    (og_tmp / f"20240101_{tok}_title.mp4").write_bytes(b"x")
    assert common._names_back(og_tmp, {"kind": common.GAVEUP, "failed": [tok]})
    assert not common._names_back(og_tmp, {"kind": common.GAVEUP, "failed": [common.og_id("b_cdefGHijk")]})


def test_youtube_accounts_by_channel_and_list_id():
    assert "youtube" in accounts.ID_PLATFORMS
    uc = "UCXuqSBlHAE6Xw-yeJA0Tunw"
    assert accounts.account_key("youtube", uc) == f"youtube:{uc}"                 # (case kept)
    assert accounts.subscription_keys("youtube", "profile", uc) == (f"youtube:{uc}", "")
    assert accounts.subscription_keys("youtube", "profile", "@linustechtips") == ("", "")
    assert accounts.subscription_keys("youtube", "collection", "PLBB231211A4F62143") == \
        ("", "youtube:list:PLBB231211A4F62143")
    assert accounts.id_named("youtube", uc) and not accounts.id_named("youtube", "LinusTechTips")
    assert accounts.parse_keys(f"youtube:{uc}\tLTT\nyoutube:list:PLx") == frozenset({f"youtube:{uc}",
                                                                                    "youtube:list:PLx"})


# ====================================================================== C5 platform folders, library, 清理
def test_rename_rules_keep_the_v013_meaning(og_tmp):
    root = og_tmp / "dl"
    for d in ("youtube/chan", "x/youtube/sub", "bilibili/bt/sub"):
        (root / d).mkdir(parents=True)
    ok, msg = relocate.rename_folder(None, root / "youtube", root / "youtube2")
    assert not ok and msg == "平台文件夹不能改名"
    ok, msg = relocate.rename_folder(None, root / "youtube" / "chan", root / "youtube" / "其他")
    assert not ok and "程序自己用的文件夹名" in msg
    ok, msg = relocate.rename_folder(None, root / "x" / "youtube" / "sub", root / "x" / "youtube" / "其他")
    assert ok, msg                                                  # (under X's author 「youtube」, as in v0.13)
    ok, msg = relocate.rename_folder(None, root / "bilibili" / "bt", root / "bilibili" / "bt2")
    assert ok, msg
    assert relocate.platform_of(root / "youtube" / "chan") == "youtube"
    assert relocate.platform_of(root / "x" / "youtube" / "其他") == "x"


def test_a_download_dir_below_a_folder_named_youtube_keeps_the_platform_folders(og_tmp):
    """v0.13 took a folder named like one of its 8 platforms, with none of them above, for that platform's own folder:
    still so when a folder named youtube holds the download dir (D:\\YouTube\\OmniGrab), which is no YouTube channel."""
    root = og_tmp / "YouTube" / "dl"
    for d in ("x/nasa", "bilibili/UP/合集_1", "douyin/a", "youtube/chan"):
        (root / d).mkdir(parents=True)
    for p in ("x", "bilibili", "douyin"):
        assert relocate.platform_of(root / p) == "", p
        ok, msg = relocate.rename_folder(None, root / p, root / (p + "2"))
        assert not ok and msg == "平台文件夹不能改名", p
    assert relocate.platform_of(root / "x" / "nasa") == "x" and relocate.platform_of(root / "bilibili" / "UP") == \
        "bilibili"
    assert relocate.platform_of(root / "youtube" / "chan") == "youtube"
    ok, msg = relocate.rename_folder(None, root / "x" / "nasa", root / "x" / "nasa2")
    assert ok, msg


def _media(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xff\xd8media")
    return path


def test_the_library_never_indexes_the_bt_folder(og_tmp):
    root = og_tmp / "dl"
    _media(root / "bt" / "show" / "ep01.mkv")
    _media(root / "bt" / "show" / "Season 1" / "ep02.mkv")
    _media(root / "x" / "bt" / "20240101_123_1.jpg")                       # X's author 「bt」: indexed
    _media(root / "youtube" / "chan" / "20240101_a~bcdEFghij_t.mp4")
    lib = Library(og_tmp / "lib.db")
    try:
        assert lib.scan(root)["files"] == 2
        rows = lib.search("", limit=10)
        assert sorted((row["platform"], row["author"], row["work_id"]) for row in rows) == [
            ("x", "bt", "123"), ("youtube", "chan", "a~bcdEFghij")]
    finally:
        lib.close()
    other = og_tmp / "other_root"
    _media(other / "BT" / "x" / "ep03.mkv")                                # (the folder name in any case)
    lib = Library(og_tmp / "lib2.db")
    try:
        assert lib.scan(other)["files"] == 0
    finally:
        lib.close()


def test_a_full_scan_forgets_what_v013_indexed_in_the_bt_folders(og_tmp):
    """After a rollback, v0.13's 重建索引 indexes <下载目录>\\bt (and a BT folder inside the download dir) as platform
    folders.  v0.14's full scan never walks them and forgets those rows; a BT folder that holds the download dir, a
    scan of some top folders only (一键恢复's earlier download folders) and a cancelled scan forget nothing."""
    base = og_tmp / "Downloads"
    root = base / "OmniGrab"
    v013 = [_media(root / "bt" / "show" / "20240101_ep01_1.mkv"), _media(root / "BT" / "show" / "20240102_ep02_1.mkv"),
            _media(root / "torrents" / "pack" / "20240103_cover_1.jpg")]
    _media(root / "x" / "nasa" / "20240101_123_1.jpg")
    lib = Library(og_tmp / "lib.db")

    def platforms() -> list:
        return sorted({r["platform"] for r in lib.search("", limit=50)})

    try:
        for p in v013:                                                 # (how v0.13's 重建索引 indexed them)
            assert lib.add_file(p, meta={"platform": p.parts[-3].lower(), "author": p.parts[-2]}, root=root)
        assert platforms() == ["bt", "torrents"]
        skip = [str(base), str(root / "torrents")]                     # (Settings.bt_skip_dirs)
        assert lib.scan(root, skip=skip, stop=lambda: True)["removed"] == 0
        assert lib.scan(root, tops={"x"}, skip=skip)["removed"] == 0
        assert platforms() == ["bt", "torrents", "x"]
        res = lib.scan(root, skip=skip)
        assert res["files"] == 1 and res["removed"] == 6, res          # (3 file rows and their 3 posts)
        assert [(r["platform"], r["work_id"]) for r in lib.search("", limit=50)] == [("x", "123")]
        assert lib.scan(root, skip=skip)["removed"] == 0
    finally:
        lib.close()
    assert all(p.is_file() for p in v013), "the files themselves stay"


def test_cleanup_never_offers_files_of_the_bt_folder(og_tmp):
    root, app = og_tmp / "dl", og_tmp / "app"
    app.mkdir()
    old = [_media(root / "bt" / "show" / "ep01.mkv.part"), _media(root / "x" / "nasa" / "20240101_1_1.jpg.part"),
           _media(root / "x" / "bt" / "20240101_2_1.jpg.part")]
    for p in old:
        os.utime(p, (1_000_000_000, 1_000_000_000))
    plan = CL.scan(root, app)
    names = {Path(i.path).name for i in plan.get("parts").items}
    assert names == {"20240101_1_1.jpg.part", "20240101_2_1.jpg.part"}
    forged = CL.CleanupItem(str(old[0]), 5)
    assert CL._allowed(plan, forged, "parts") is not None                  # (a hand-built plan cannot reach it)
    assert CL._allowed(plan, CL.CleanupItem(str(old[1]), 5), "parts") is None


def test_the_indexer_never_gets_a_bt_tasks_files():
    from cozone.gui.mw_dialogs import DialogsMixin

    pushed, file_events = [], []
    fake = types.SimpleNamespace(_indexer=types.SimpleNamespace(push=lambda path, **k: pushed.append(path)),
                                 _marks_new=lambda st: False,
                                 bridge=types.SimpleNamespace(input_file_saved=types.SimpleNamespace(
                                     emit=lambda *event: file_events.append(event))))
    bt = TaskState(TaskSpec(url="magnet:?xt=urn:btih:" + "a" * 40, platform="bt", kind="single", out_dir="."))
    yt = TaskState(TaskSpec(url="https://youtu.be/dQw4w9WgXcQ", platform="youtube", kind="single", out_dir="."))
    DialogsMixin._on_file_saved(fake, bt, "ok", "D:\\dl\\bt\\show\\ep01.mkv")
    DialogsMixin._on_file_saved(fake, yt, "ok", "D:\\dl\\youtube\\c\\v.mp4")
    assert pushed == ["D:\\dl\\youtube\\c\\v.mp4"]
    assert file_events == [(bt.id, "", "ok", "D:\\dl\\bt\\show\\ep01.mkv"),
                           (yt.id, "", "ok", "D:\\dl\\youtube\\c\\v.mp4")]


# ====================================================================== C4 settings
V014_DEFAULTS = {"bt_dir": "", "bt_down_kb": 0, "bt_up_kb": 1024, "bt_port": 0, "bt_upnp": False, "bt_dht": True,
                 "bt_pex": True, "bt_lsd": True, "bt_encryption": "enabled", "bt_connections": 500,
                 "bt_meta_minutes": 30, "bt_stall_minutes": 60, "bt_pick_files": True, "bt_keep_awake": True,
                 "bt_notice_ack": 0, "yt_codec": "compat", "yt_pace": "safe"}
V013_PLATFORMS = ["instagram", "x", "threads", "weibo", "bilibili", "douyin", "tiktok", "xiaohongshu"]


def test_settings_platform_tables_and_defaults():
    import tests.test_contracts_v017_platforms as v017      # (v0.17: only the new platforms' keys may follow)

    v017.declared_append(V013_PLATFORMS + ["youtube"], SET.PLATFORMS)
    assert "bt" not in SET.PLATFORMS
    assert SET.LOGIN_PLATFORMS == V013_PLATFORMS + [k for k in v017.P.V048_KEYS if v017.P.builtin(k)]  # v0.48 netdisk

    v017.declared_append({"instagram": 1, "x": 2, "threads": 2, "weibo": 3, "bilibili": 3, "douyin": 3,
                          "tiktok": 2, "xiaohongshu": 1, "youtube": 1, "bt": 2}, SET.DEFAULT_LIMITS)
    assert SET.DEFAULT_SLEEP["youtube"] == 1.0 and "bt" not in SET.DEFAULT_SLEEP
    s = SET.Settings()
    for k, v in V014_DEFAULTS.items():
        assert getattr(s, k) == v and type(getattr(s, k)) is type(v), k
    assert (s.limits["youtube"], s.limits["bt"], s.sleep["youtube"]) == (1, 2, 1.0)
    assert set(s.proxy_policy) == set(s.proxy_custom) == set(s.quality_cap) == set(s.cookies) == set(SET.PLATFORMS)
    assert SET.YT_PACE_WAIT == {"safe": (10.0, 20.0), "fast": (3.0, 3.0)} and set(SET.YT_PACE_WAIT) == set(SET.YT_PACES)
    assert (SET.BT_ENCRYPTIONS, SET.YT_CODECS, SET.YT_PACES) == (("enabled", "forced", "disabled"),
                                                                  ("compat", "best"), ("safe", "fast"))
    assert tuple(SET.BT_SETTING_OF) == BT_LIMIT_KEYS and all(hasattr(s, n) for n in SET.BT_SETTING_OF.values())
    assert s.bt_limits() == {"down_kb": 0, "up_kb": 1024, "port": 0, "upnp": False, "dht": True, "pex": True,
                             "lsd": True, "encryption": "enabled", "connections": 500, "meta_minutes": 30,
                             "stall_minutes": 60, "keep_awake": True}
    assert s.yt_options() == {"codec": "compat", "pace": "safe"}


def test_settings_save_load_round_trip(fresh_appdata, og_tmp):
    s = SET.Settings.load()
    assert s.load_errors == [] and all(getattr(s, k) == v for k, v in V014_DEFAULTS.items())
    s.save()
    data = json.loads((fresh_appdata / "settings.json").read_text("utf-8"))
    assert {k: data[k] for k in V014_DEFAULTS} == V014_DEFAULTS
    assert data["limits"]["youtube"] == 1 and data["limits"]["bt"] == 2 and data["cookies"]["youtube"]["mode"] == "auto"
    s.out_dir = str(og_tmp / "dl")
    changed = {"bt_dir": str(og_tmp / "torrents"), "bt_down_kb": 5000, "bt_up_kb": 0, "bt_port": 6881,
               "bt_upnp": True, "bt_dht": False, "bt_pex": False, "bt_lsd": False, "bt_encryption": "forced",
               "bt_connections": 10, "bt_meta_minutes": 1440, "bt_stall_minutes": 0, "bt_pick_files": False,
               "bt_keep_awake": False, "bt_notice_ack": 3, "yt_codec": "best", "yt_pace": "fast"}
    for k, v in changed.items():
        setattr(s, k, v)
    s.limits["bt"], s.limits["youtube"] = 4, 2
    s.save()
    t = SET.Settings.load()
    assert t.load_errors == [] and {k: getattr(t, k) for k in changed} == changed
    assert (t.limits["bt"], t.limits["youtube"]) == (4, 2)
    assert t.bt_root() == changed["bt_dir"] and t.yt_options({"x": 1}) == {"x": 1, "codec": "best", "pace": "fast"}
    assert t.bt_limits()["connections"] == 10 and t.bt_limits()["encryption"] == "forced"


BAD_VALUES = [("bt_dir", "relative\\bt"), ("bt_dir", 5), ("bt_dir", "<out>"), ("bt_dir", "<out>\\x"),
              ("bt_dir", "<out>\\Bilibili\\t"), ("bt_dir", "<out>\\youtube"), ("bt_dir", "D:\\a:b"),
              ("bt_dir", "D:\\a?b"), ("bt_down_kb", -1), ("bt_down_kb", SET.BT_KB_MAX + 1), ("bt_down_kb", "fast"),
              ("bt_down_kb", 1.5), ("bt_down_kb", True), ("bt_up_kb", -5), ("bt_up_kb", None), ("bt_port", -1),
              ("bt_port", 65536), ("bt_port", "x"), ("bt_upnp", "maybe"), ("bt_upnp", 2), ("bt_dht", None),
              ("bt_pex", []), ("bt_lsd", "?"), ("bt_encryption", "always"), ("bt_encryption", 1),
              ("bt_connections", 9), ("bt_connections", 5001), ("bt_meta_minutes", 0), ("bt_meta_minutes", 1441),
              ("bt_stall_minutes", -1), ("bt_stall_minutes", 1441), ("bt_pick_files", "x"), ("bt_keep_awake", 3),
              ("bt_notice_ack", -1), ("bt_notice_ack", "v1"), ("yt_codec", "av1"), ("yt_codec", None),
              ("yt_pace", "slow"), ("yt_pace", 3)]


@pytest.mark.parametrize("key,bad", BAD_VALUES)
def test_every_bad_value_gives_its_default_and_a_note(fresh_appdata, og_tmp, key, bad):
    out = str(og_tmp / "dl")
    if isinstance(bad, str):
        bad = bad.replace("<out>", out)
    (fresh_appdata / "settings.json").write_text(json.dumps({"out_dir": out, key: bad}), "utf-8")
    s = SET.Settings.load()
    assert getattr(s, key) == V014_DEFAULTS[key]
    assert len(s.load_errors) == 1 and s.load_errors[0].startswith(f"{key} = "), s.load_errors
    if key == "bt_dir":
        assert "已恢复默认" in s.load_errors[0] and s.bt_root() == os.path.join(out, "bt")


@pytest.mark.parametrize("key,given,want", [
    ("bt_encryption", " Forced ", "forced"), ("yt_codec", "BEST", "best"), ("yt_pace", "Fast", "fast"),
    ("bt_port", "6881", 6881), ("bt_port", 65535, 65535), ("bt_down_kb", SET.BT_KB_MAX, SET.BT_KB_MAX),
    ("bt_connections", 5000, 5000), ("bt_meta_minutes", 1, 1), ("bt_stall_minutes", 0, 0), ("bt_upnp", 1, True),
    ("bt_dir", "  D:\\torrents  ", "D:\\torrents"), ("bt_dir", "<out>\\torrents", "<out>\\torrents"),
    ("bt_dir", "<out>\\bt\\sub", "<out>\\bt\\sub"), ("bt_dir", "\\\\nas\\share\\bt", "\\\\nas\\share\\bt"),
    ("bt_dir", "<out>\\x2", "<out>\\x2")])
def test_good_values_load_without_a_note(fresh_appdata, og_tmp, key, given, want):
    out = str(og_tmp / "dl")
    given = given.replace("<out>", out) if isinstance(given, str) else given
    want = want.replace("<out>", out) if isinstance(want, str) else want
    (fresh_appdata / "settings.json").write_text(json.dumps({"out_dir": out, key: given}), "utf-8")
    s = SET.Settings.load()
    assert s.load_errors == [] and getattr(s, key) == want


def test_bt_dir_rule():
    out = "D:\\dl"
    assert SET.bt_dir_problem("", out) == "" and SET.bt_dir_problem("E:\\bt", out) == ""
    assert SET.bt_dir_problem("D:\\dl\\torrents", out) == "" and SET.bt_dir_problem("D:\\dl\\BT\\x", out) == ""
    assert SET.bt_dir_problem("D:\\", out) == "" and SET.bt_dir_problem("D:\\dl\\x", "") == ""
    assert SET.bt_dir_problem("D:\\DL\\", out) == "不能是下载目录本身"
    for p in LIBRARY_PLATFORMS:
        assert SET.bt_dir_problem(f"D:\\dl\\{p.upper()}\\sub", out) == f"不能放在下载目录的平台文件夹（{p}）里"
    for bad in ("bt", "D:bt", "\\bt", "D:\\a|b", "D:\\a\x01b"):
        assert SET.bt_dir_problem(bad, out) == "不是完整的文件夹路径", bad
    assert SET.bt_dir_problem(None, out) == "不是文件夹路径"


def _v013_tree() -> Path:
    import importlib.util

    spec = importlib.util.spec_from_file_location("behaviour_diff_c014", Path(__file__).parent / "tools" /
                                                  "behaviour_diff.py")
    bd = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = bd
    spec.loader.exec_module(bd)
    try:
        return bd.tree_for_ref(bd.V013_REF)
    except (bd.GateError, OSError) as e:
        pytest.skip(f"{bd.V013_REF} is not available here ({e})")


# the same driver on either tree (only what v0.13 has): write = a settings.json and tasks of v0.13's own making; read
# = what that tree makes of the files of the other one, then its own save of them
_CHILD = r'''
import json, sys
from pathlib import Path
tree, mode, work = sys.argv[1:4]
sys.path.insert(0, tree)
# either tree: the v0.13 archive holds the omnigrab package, the working tree cozone
package = "cozone" if (Path(tree) / "cozone" / "__init__.py").is_file() else "omnigrab"
og = __import__(package)
assert Path(og.__file__).resolve().is_relative_to(Path(tree).resolve()), og.__file__
from importlib import import_module
S = import_module(package + ".core.settings")
models = import_module(package + ".core.models")
task_state = import_module(package + ".core.task_state")
TaskOptions, TaskSpec = models.TaskOptions, models.TaskSpec
TaskState = task_state.TaskState
work = Path(work)
out = {}
if mode == "write":
    s = S.Settings()
    s.out_dir = str(work / "dl")
    s.limits["x"] = 1
    s.proxy_policy["weibo"] = "direct"
    s.save()
    specs = [TaskSpec(url="https://x.com/nasa", platform="x", kind="profile", out_dir=s.out_dir, id="t13x",
                      options=TaskOptions(max_items=5, speed_limit_kb=100, min_free_mb=2048)),
             TaskSpec(url="https://www.bilibili.com/video/BV1xx411c7mD", platform="bilibili", kind="single",
                      out_dir=s.out_dir, id="t13b", options=TaskOptions(max_height=720, dry_run=True))]
    tasks = [TaskState(sp).to_dict() for sp in specs]
    (work / "tasks13.json").write_text(json.dumps(tasks, ensure_ascii=False), "utf-8")
else:
    s = S.Settings.load()
    out["errors"] = list(s.load_errors)
    out["settings"] = {k: getattr(s, k) for k in ("out_dir", "limits", "sleep", "proxy_policy", "quality_cap",
                                                   "cookies", "max_tasks", "min_free_gb")}
    out["tasks"] = [TaskState.from_dict(d).to_dict()
                    for d in json.loads((work / "tasks14.json").read_text("utf-8"))]
    s.save()
(work / (mode + ".out.json")).write_text(json.dumps(out, ensure_ascii=False), "utf-8")
print("@@CHILD ok")
'''


def _run_child(tree: Path, mode: str, work: Path, appdata: Path, child_env) -> dict:
    script = work / "child013.py"
    script.write_text(_CHILD, "utf-8")
    env = child_env(appdata)
    env.pop("PYTHONPATH", None)
    p = subprocess.run([sys.executable, "-I", "-X", "utf8", str(script), str(tree), mode, str(work)], env=env,
                       capture_output=True, timeout=120, cwd=str(work))
    text = p.stdout.decode("utf-8", "replace") + p.stderr.decode("utf-8", "replace")
    assert p.returncode == 0 and "@@CHILD ok" in text, text[-3000:]
    return json.loads((work / f"{mode}.out.json").read_text("utf-8"))


def test_settings_and_tasks_round_trip_with_v013(og_tmp, fresh_appdata, child_env):
    """v0.13 (the 64574b0 archive) writes its settings.json and tasks; v0.14 reads them as they are.  v0.14 writes its
    own (BT / YouTube keys, a BT and a YouTube task); v0.13 reads them without one note and loses only the v0.14 keys;
    v0.14 reads v0.13's save of them back."""
    old = _v013_tree()
    work = og_tmp / "w"
    work.mkdir()
    old_app = og_tmp / "app13"                                  # (v0.13's own %APPDATA%)
    _run_child(old, "write", work, old_app, child_env)
    (fresh_appdata / "settings.json").write_bytes((old_app / "OmniGrab" / "settings.json").read_bytes())
    s = SET.Settings.load()
    assert s.load_errors == [] and all(getattr(s, k) == v for k, v in V014_DEFAULTS.items())
    assert (s.limits["x"], s.limits["youtube"], s.limits["bt"], s.sleep["youtube"]) == (1, 1, 2, 1.0)
    assert s.proxy_policy == {**{p: "global" for p in SET.PLATFORMS}, "weibo": "direct"}
    assert set(s.cookies) == set(SET.PLATFORMS) and s.quality_cap["youtube"] == 0
    raw13 = json.loads((work / "tasks13.json").read_text("utf-8"))
    again = [TaskState.from_dict(json.loads(json.dumps(d))).to_dict() for d in raw13]
    assert json.dumps(again, ensure_ascii=False) == json.dumps(raw13, ensure_ascii=False), "v0.13's entries as is"
    # ---- v0.14 -> v0.13
    s.out_dir = str(og_tmp / "dl")
    s.bt_dir, s.bt_up_kb, s.yt_codec, s.bt_notice_ack = str(og_tmp / "torrents"), 512, "best", 1
    s.limits["bt"] = 3
    s.save()
    new_app = og_tmp / "app14"
    (new_app / "OmniGrab").mkdir(parents=True)
    (new_app / "OmniGrab" / "settings.json").write_bytes((fresh_appdata / "settings.json").read_bytes())
    bt = TaskSpec(url=MAGNET, platform="bt", kind="single", out_dir=str(og_tmp / "dl" / "bt"), id="t14bt",
                  options=TaskOptions(bt={"root": str(og_tmp / "dl" / "bt"), "files": [0, 2], "up_kb": 512}))
    yt = TaskSpec(url="https://www.youtube.com/watch?v=dQw4w9WgXcQ", platform="youtube", kind="single",
                  out_dir=s.out_dir, id="t14yt", options=TaskOptions(yt={"codec": "best", "pace": "safe"}))
    x = TaskSpec(url="https://x.com/nasa", platform="x", kind="profile", out_dir=s.out_dir, id="t14x")
    tasks14 = [TaskState(sp).to_dict() for sp in (bt, yt, x)]
    (work / "tasks14.json").write_text(json.dumps(tasks14, ensure_ascii=False), "utf-8")
    got = _run_child(old, "read", work, new_app, child_env)
    assert got["errors"] == [], "v0.13 reads a v0.14 settings.json without a single note"
    assert got["settings"]["out_dir"] == s.out_dir and got["settings"]["limits"]["bt"] == 3
    assert got["settings"]["limits"]["youtube"] == 1 and got["settings"]["proxy_policy"]["youtube"] == "global"
    by_id = {d["spec"]["id"]: d for d in got["tasks"]}
    assert set(by_id) == {"t14bt", "t14yt", "t14x"}
    assert "bt" not in by_id["t14bt"]["spec"]["options"] and "yt" not in by_id["t14yt"]["spec"]["options"]
    assert by_id["t14bt"]["spec"]["url"] == MAGNET and by_id["t14x"] == tasks14[2], "the x task as v0.14 wrote it"
    saved13 = json.loads((new_app / "OmniGrab" / "settings.json").read_text("utf-8"))
    assert not [k for k in saved13 if k.startswith(("bt_", "yt_"))], "(declared loss: v0.13 drops the v0.14 keys)"
    (fresh_appdata / "settings.json").write_text(json.dumps(saved13), "utf-8")
    t = SET.Settings.load()
    assert t.load_errors == [] and t.bt_dir == "" and t.yt_codec == "compat" and t.limits["bt"] == 3


def test_task_options_bt_yt_round_trip():
    x = TaskSpec(url="https://x.com/nasa", platform="x", kind="profile", out_dir="D:\\dl")
    d = x.to_dict()
    assert "bt" not in d["options"] and "yt" not in d["options"] and json.loads(x.to_json()) == d
    assert set(TaskState(x).to_dict()["spec"]["options"]) == set(d["options"]) - {"rescan"}
    opts = {"root": "D:\\dl\\bt", "incomplete": "D:\\dl\\bt\\.incomplete\\" + IDENT[:16], "files": [0, 2],
            "up_kb": 1024, "peers": ["127.0.0.1:6881"]}
    bt = TaskSpec(url=MAGNET, platform="bt", kind="single", out_dir="D:\\dl\\bt", options=TaskOptions(bt=opts))
    saved = json.loads(json.dumps(TaskState(bt).to_dict()))
    assert saved["spec"]["options"]["bt"] == opts and "yt" not in saved["spec"]["options"]
    back = TaskState.from_dict(saved)
    assert back.spec.options.bt == opts and back.spec.options.yt is None
    assert TaskSpec.from_json(bt.to_json()).options.bt == opts
    yt = TaskSpec(url="https://youtu.be/dQw4w9WgXcQ", platform="youtube", kind="single", out_dir="D:\\dl",
                  options=TaskOptions(yt={"codec": "best", "pace": "fast"}))
    assert TaskSpec.from_json(yt.to_json()).options.yt == {"codec": "best", "pace": "fast"}
    for junk in ([1], "x", 3, True):
        sp = TaskSpec.from_dict({"url": MAGNET, "platform": "bt", "kind": "single", "out_dir": ".",
                                 "options": {"bt": junk, "yt": junk}})
        assert sp.options.bt is None and sp.options.yt is None
    raw = {"url": MAGNET, "platform": "bt", "kind": "single", "out_dir": ".", "options": {"bt": {"files": [1]}}}
    TaskSpec.from_dict(raw).options.bt["files"].append(2)
    assert raw["options"]["bt"]["files"] == [1], "a copy, never the caller's dict"


# ====================================================================== C4 _refresh_spec
def _refresh(s: SET.Settings, spec: TaskSpec) -> TaskSpec:
    from cozone.gui.main_window import MainWindow

    fake = types.SimpleNamespace(s=s, _max_height_for_spec=lambda sp: s.max_height_for(sp.platform),
                                 _subscription_of=lambda sp: None, _folder_hint=lambda sub: "")
    errors = []
    def run():
        try:
            MainWindow._refresh_spec(fake, spec)
        except BaseException as exc:
            errors.append(exc)
    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(5)
    assert not worker.is_alive(), "the real scheduler refresh hook did not return"
    if errors:
        raise errors[0]
    return spec


def _bt_task(**opts) -> TaskSpec:
    return TaskSpec(url=MAGNET, platform="bt", kind="single", out_dir="somewhere",
                    options=TaskOptions(speed_limit_kb=300, file_workers=8, chunks=16, date_from="20240101",
                                        date_to="20240131", stop_on_existing=10, max_items=5, max_height=720,
                                        max_file_mb=100, images=False, captions=True, sleep=3.0, dry_run=True,
                                        **opts))


def test_refresh_spec_bt_never_started_takes_the_current_root(fresh_appdata, og_tmp, monkeypatch):
    # (v0.26.2: built-in BT download retired - refresh refuses before any root / settings work, spec untouched)
    monkeypatch.setattr(SET, "system_proxy", lambda: "http://127.0.0.1:7890")
    s = SET.Settings(out_dir=str(og_tmp / "dl"), proxy="http://127.0.0.1:1080", min_free_gb=3.0, bt_down_kb=900)
    spec = _bt_task()
    before = spec.to_json()
    with pytest.raises(ER.UnsupportedError, match="已移除"):
        _refresh(s, spec)
    assert spec.to_json() == before
    with pytest.raises(ER.UnsupportedError, match="未开启"):
        SET.refresh_bt_spec(spec, s)
    assert spec.to_json() == before and spec.out_dir == "somewhere"
    assert not (og_tmp / "dl").exists(), "no download directory is created for a refused refresh"


def test_refresh_spec_bt_keeps_the_pinned_root(fresh_appdata, og_tmp):
    # (v0.26.2: a pinned historical root no longer refreshes - BT refresh refuses outright, even with data there)
    s = SET.Settings(out_dir=str(og_tmp / "dl"))
    root = str(og_tmp / "dl" / "bt")
    inc = TM.incomplete_dir(root, IDENT)
    assert inc == os.path.join(root, ".incomplete", IDENT[:16])
    TM.save_state(IDENT, root=root, incomplete=inc, files=[0, 2], name="show")    # (the engine's first start)
    os.makedirs(inc)
    Path(inc, "show").write_bytes(b"x")                                 # (and the data it wrote there)
    spec = _bt_task(bt={"root": root, "incomplete": inc, "files": [0, 2]})
    before = spec.to_json()
    for _ in range(2):
        with pytest.raises(ER.UnsupportedError, match="已移除"):
            _refresh(s, spec)
        assert spec.to_json() == before and spec.out_dir == "somewhere"
    s.out_dir, s.bt_dir = str(og_tmp / "elsewhere"), str(og_tmp / "torrents")
    with pytest.raises(ER.UnsupportedError, match="未开启"):
        SET.refresh_bt_spec(spec, s)
    assert spec.to_json() == before


def test_refresh_spec_bt_drops_junk_of_the_kept_keys(fresh_appdata, og_tmp):
    # (v0.26.2: refresh refuses whatever the historical options.bt holds; BT_KEPT stays for reading old records)
    s = SET.Settings(out_dir=str(og_tmp / "dl"))
    for bt in ({"root": 5, "incomplete": "D:\\x", "files": [1, -1], "torrent": "  ", "peers": "x",
                "down_kb": "junk", "extra": 1},
               {"files": [3, 1, 3], "torrent": "C:\\a.torrent", "peers": ["127.0.0.1:1"]}):
        spec = _bt_task(bt=bt)
        before = spec.to_json()
        with pytest.raises(ER.UnsupportedError, match="已移除"):
            _refresh(s, spec)
        assert spec.to_json() == before
    assert set(BT_KEPT) >= {"torrent", "root", "incomplete", "files", "peers"}


def test_refresh_spec_youtube_and_the_others(fresh_appdata, og_tmp, monkeypatch):
    monkeypatch.setattr(SET, "system_proxy", lambda: None)
    s = SET.Settings(out_dir=str(og_tmp / "dl"), proxy="http://127.0.0.1:1080", yt_codec="best", yt_pace="fast")
    s.quality_cap["youtube"] = 1080
    (fresh_appdata / "cookies").mkdir(exist_ok=True)
    SET.login_cookie_file("youtube").write_text("# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tx\n",
                                                "utf-8")
    yt = TaskSpec(url="https://youtu.be/dQw4w9WgXcQ", platform="youtube", kind="single", out_dir="x",
                  options=TaskOptions(yt={"codec": "compat", "keep": 1}))
    _refresh(s, yt)
    assert yt.options.yt == {"codec": "best", "pace": "fast", "keep": 1} and yt.cookies is None
    assert yt.out_dir == s.out_dir and yt.proxy == "http://127.0.0.1:1080" and yt.options.max_height == 1080
    s.proxy_policy["youtube"] = "direct"
    assert _refresh(s, yt).proxy is None
    x = _refresh(s, TaskSpec(url="https://x.com/nasa", platform="x", kind="profile", out_dir="x"))
    assert x.options.yt is None and x.options.bt is None and "yt" not in x.to_dict()["options"]


# ====================================================================== C4 cookie_spec / proxy_for
def test_youtube_and_bt_never_get_cookies_and_bt_never_a_proxy(fresh_appdata, monkeypatch):
    monkeypatch.setattr(SET, "system_proxy", lambda: "http://127.0.0.1:7890")
    s = SET.Settings()
    for p in ("youtube", "bt"):
        SET.login_cookie_file(p).write_text("# Netscape HTTP Cookie File\n.x.com\tTRUE\t/\tTRUE\t0\ta\tb\n", "utf-8")
        s.cookies[p] = {"mode": "browser", "browser": "firefox", "file": ""}
        assert s.cookie_spec(p) is None
    s.cookies["x"] = {"mode": "browser", "browser": "firefox", "file": ""}
    assert s.cookie_spec("x") == {"browser": "firefox"}                 # (the platforms with a login: as before)
    assert s.proxy_for("bt") is None and s.proxy_for("youtube") == "http://127.0.0.1:7890"
    s.proxy = "socks5://127.0.0.1:1080"
    s.proxy_policy["bt"], s.proxy_custom["bt"] = "custom", "http://127.0.0.1:3128"
    assert s.proxy_for("bt") is None and s.proxy_for("youtube") == "socks5://127.0.0.1:1080"
    s.proxy_policy["youtube"], s.proxy_custom["youtube"] = "custom", "http://127.0.0.1:3128"
    assert s.proxy_for("youtube") == "http://127.0.0.1:3128"


# ====================================================================== C4 LOGIN_PLATFORMS everywhere
@pytest.mark.parametrize("mod", ["cozone/gui/login_dialog.py", "cozone/gui/cookie_dialog.py",
                                 "cozone/core/cookies.py", "cozone/gui/mw_tray.py", "cozone/gui/mw_dialogs.py",
                                 "cozone/gui/mw_subscriptions.py"])
def test_the_login_code_walks_the_login_platforms_only(mod):
    tree = ast.parse((ROOT / mod).read_text("utf-8"))
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    names |= {a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names}
    assert "PLATFORMS" not in names and "LOGIN_PLATFORMS" in names


def test_the_login_tables_have_no_youtube(fresh_appdata):
    from cozone.core import cookies as CK
    from cozone.gui import login_dialog as ld

    assert set(ld.LOGIN_URLS) == set(ld.COOKIE_DOMAINS) == set(ld.SESSION_KEYS) == set(SET.LOGIN_PLATFORMS)
    assert set(CK.SESSION_COOKIES) <= set(SET.LOGIN_PLATFORMS) and set(CK.SESSION_DOMAINS) <= set(SET.LOGIN_PLATFORMS)
    s = SET.Settings()
    assert set(CK.all_cookie_status(s)) == set(SET.LOGIN_PLATFORMS)
    assert CK.need_login_hint("youtube", s) == "" and CK.need_login_hint("bt", s) == ""
    assert CK.need_login_hint("x", s) == "（未配置登录 Cookie）"
    CK.write_login_meta("youtube", nickname="YT someone")
    CK.write_login_meta("x", nickname="X someone")
    assert CK.known_nicknames() == ["X someone"]


@pytest.fixture(scope="module")
def qapp_mod(request):
    from tests import qt_helpers

    return qt_helpers.qapp(request)


@pytest.fixture
def lite_login(monkeypatch):
    from cozone.core import autostart
    from cozone.gui import login_dialog as ld

    monkeypatch.setattr(autostart, "set_enabled", lambda on: True)
    monkeypatch.setattr(ld, "_webengine", False)          # the lite dialogs: never QtWebEngine in this process


def test_the_login_and_cookie_windows_have_no_youtube_row(qapp_mod, lite_login, fresh_appdata, og_tmp):
    from cozone.gui.cookie_dialog import COL_PLATFORM, CookieStatusDialog
    from cozone.gui.login_dialog import LoginManager
    from cozone.gui.settings_dialog import SettingsDialog

    s = SET.Settings.load()
    s.out_dir = str(og_tmp / "dl")
    s.cookies["youtube"] = {"mode": "browser", "browser": "edge", "file": ""}
    dlg = SettingsDialog(s, None)
    try:
        for t in (dlg.plat, dlg.px, dlg.quality_table):
            # (v0.17: YouTube is the last of the older platforms; the rows of the platforms added since follow it)
            assert [t.item(r, 0).text() for r in range(t.rowCount())] == [PLATFORM_LABELS[Platform(p)]
                                                                        for p in SET.PLATFORMS]
            assert SET.PLATFORMS[8] == "youtube" and t.item(8, 0).text() == "YouTube"
            assert t.rowCount() == len(SET.PLATFORMS)
        assert [dlg.ck.item(r, 0).text() for r in range(dlg.ck.rowCount())] == \
            [PLATFORM_LABELS[Platform(p)] for p in SET.LOGIN_PLATFORMS]
        assert set(dlg._ckw) == set(SET.LOGIN_PLATFORMS) and dlg._lim["youtube"].value() == 1
        dlg._lim["youtube"].setValue(2)
        dlg._save()
    finally:
        dlg.deleteLater()
    t = SET.Settings.load()
    assert t.limits["youtube"] == 2 and t.cookies["youtube"]["browser"] == "edge" and t.limits["bt"] == 2
    cd = CookieStatusDialog(None, s)
    try:
        assert cd.wait_idle(10)
        labels = [cd.table.item(r, COL_PLATFORM).text() for r in range(cd.table.rowCount())]
        assert labels == [PLATFORM_LABELS[Platform(p)] for p in SET.LOGIN_PLATFORMS] and "youtube" not in cd.statuses
    finally:
        cd.shutdown()
        cd.deleteLater()
    lm = LoginManager(None, s)
    try:
        assert [lm.table.item(r, 0).text() for r in range(lm.table.rowCount())] == \
            [PLATFORM_LABELS[Platform(p)] for p in SET.LOGIN_PLATFORMS]
    finally:
        lm.deleteLater()


@pytest.fixture
def win(qapp_mod, fresh_appdata, og_tmp):
    from cozone.gui.main_window import MainWindow

    s = SET.Settings.load()
    s.out_dir = str(og_tmp / "dl")
    s.restore_tasks, s.check_updates, s.max_tasks = False, False, 0
    w = MainWindow(s)
    w._set_paused(True)
    yield w
    w.hide()
    w._health_timer.stop()
    w.sched.shutdown()
    if w._indexer is not None:
        w._indexer.stop()


def test_no_login_entry_or_window_for_youtube_and_bt(win, monkeypatch):
    from PySide6.QtWidgets import QApplication

    from cozone.core import scheduler as S
    from cozone.gui import mw_tasks as mwt

    w = win

    class _Menu(mwt.QMenu):
        last = None

        def exec(self, *a, **k):
            _Menu.last = self
            return None

    monkeypatch.setattr(mwt, "QMenu", _Menu)

    def opened(*a, **k):
        raise AssertionError(f"a login window was opened: {a!r}")

    monkeypatch.setattr(mwt, "LoginBrowser", opened)

    def menu(st) -> list[str]:
        w.bridge.changed.emit(st)
        QApplication.processEvents()
        w._reselect([st.id])
        w._context_menu(w.table.viewport().rect().center())
        return [a.text().split("\t")[0] for a in _Menu.last.actions() if not a.isSeparator()]

    for url, p in (("https://youtu.be/dQw4w9WgXcQ", "youtube"),):
        for status, kind in ((S.NEED_LOGIN, "need_login"), (S.NEED_VERIFY, "need_verify"), (S.DONE, "need_login")):
            st = w.sched.add(TaskSpec(url=url, platform=p, kind="single", out_dir=w.s.out_dir))
            st.status, st.error_kind = status, kind
            entries = menu(st)
            assert not [e for e in entries if "登录" in e or "处理验证" in e], (p, status, entries)
            w._login_and_retry(p, [st])
            assert w._handle_verify(p, [st]) == 0
    # (v0.26.2: a magnet can no longer enter the queue at all, so no BT login / verify entry can exist)
    with pytest.raises(ER.UnsupportedError, match="未开启"):
        w.sched.add(TaskSpec(url=MAGNET, platform="bt", kind="single", out_dir=w.s.out_dir))
    assert not [t for t in w.sched.tasks.values() if t.spec.platform == "bt"]
    x = w.sched.add(TaskSpec(url="https://x.com/nasa", platform="x", kind="profile", out_dir=w.s.out_dir))
    x.status, x.error_kind = S.NEED_LOGIN, "need_login"
    # (the platforms with a login: as before - v0.16: one entry, the first one 「登录 X 并重试」 of gui.mw_safety)
    entries = menu(x)
    assert [e for e in entries if e.startswith("登录 X / Twitter")] == ["登录 X / Twitter 并重试"], entries
    # a 「需要人工验证」 notice is never taken for YouTube's (its 「处理验证」 would open a login window)
    assert w._verify_notice_platform(S.VERIFY_NOTICE_TITLE, "YouTube 带登录的任务已暂停") == ""
    assert w._verify_notice_platform(S.VERIFY_NOTICE_TITLE, "抖音 带登录的任务已暂停") == "douyin"


# ====================================================================== C5 the BT layout
def test_bt_layout_constants_and_roots(fresh_appdata, og_tmp):
    assert (TM.BT_APP_DIR, TM.TORRENTS_DIR, TM.RESUME_DIR, TM.STATE_DIR) == ("bt", "torrents", "resume", "state")
    assert (TM.INCOMPLETE_DIR, TM.INCOMPLETE_HEX, TM.DHT_NODES_FILE) == (".incomplete", 16, "dht_nodes.dat")
    assert TM.bt_root("D:\\dl") == "D:\\dl\\bt" and TM.bt_root("D:\\dl", " E:\\t ") == "E:\\t"
    v2 = "m" + "ab" * 32
    assert TM.incomplete_dir("D:\\dl\\bt", v2) == "D:\\dl\\bt\\.incomplete\\" + v2[:16]
    with pytest.raises(ValueError):
        TM.incomplete_dir("D:\\dl\\bt", "../x")
    assert TM.magnet_ident(MAGNET) == IDENT and TM.magnet_ident("https://x.com") == ""
    assert TM.magnet_ident("magnet:?xt=urn:btih:xyz") == ""
    assert TM.state_idents() == [] and TM.pinned_roots() == []
    assert not (fresh_appdata / "bt").exists(), "reading creates nothing"
    TM.save_state(IDENT, root="E:\\t")
    TM.save_state(v2, root="D:\\dl\\bt")
    TM.save_state("b" * 40, name="no root yet")
    assert TM.state_idents() == sorted([IDENT, v2, "b" * 40]) and TM.pinned_roots() == ["D:\\dl\\bt", "E:\\t"]
    assert TM.resume_path(IDENT) == fresh_appdata / "bt" / "resume" / f"{IDENT}.fastresume"
    assert TM.torrent_path(IDENT).parent == fresh_appdata / "bt" / "torrents"


def test_bt_skip_dirs(fresh_appdata, og_tmp):
    out = og_tmp / "dl"
    s = SET.Settings(out_dir=str(out))
    assert s.bt_root() == str(out / "bt") and s.bt_skip_dirs() == []
    s.bt_dir = str(out / "torrents")
    assert s.bt_root() == s.bt_dir and s.bt_skip_dirs() == [s.bt_dir]
    TM.save_state(IDENT, root=str(og_tmp / "old_root"))
    TM.save_state("b" * 40, root=str(out / "x"))                       # (hand-edited: a platform folder, never)
    TM.save_state("c" * 40, root=str(out))                             # (... nor the download dir itself)
    TM.save_state("d" * 40, root=str(out / "torrents"))                # (the same folder twice: once)
    assert s.bt_skip_dirs() == [str(out / "torrents"), str(og_tmp / "old_root")]
    s.bt_dir = ""
    assert s.bt_skip_dirs() == [str(out / "torrents"), str(og_tmp / "old_root")], "pinned roots stay skipped"


def test_library_and_cleanup_skip_a_custom_bt_dir(fresh_appdata, og_tmp):
    root, app = og_tmp / "dl", og_tmp / "app"
    app.mkdir()
    s = SET.Settings(out_dir=str(root), bt_dir=str(root / "torrents"))
    _media(root / "torrents" / "show" / "ep01.mkv")
    _media(root / "bt" / "other" / "ep02.mkv")                         # (<下载目录>\bt, while bt_dir points elsewhere)
    _media(root / "x" / "nasa" / "20240101_123_1.jpg")
    lib = Library(og_tmp / "lib.db")
    try:
        assert lib.scan(root)["files"] == 2, "(without the skip the custom folder would be indexed)"
    finally:
        lib.close()
    lib = Library(og_tmp / "lib2.db")
    try:
        assert lib.scan(root, skip=s.bt_skip_dirs())["files"] == 1
        assert [r["work_id"] for r in lib.search("", limit=10)] == ["123"]
    finally:
        lib.close()
    parts = [_media(root / "torrents" / "show" / "ep01.mkv.part"), _media(root / "bt" / "other" / "a.part"),
             _media(root / "x" / "nasa" / "20240101_1_1.jpg.part")]
    for p in parts:
        os.utime(p, (1_000_000_000, 1_000_000_000))
    plan = CL.scan(root, app, bt_dirs=s.bt_skip_dirs())
    assert {Path(i.path).name for i in plan.get("parts").items} == {"20240101_1_1.jpg.part"}
    assert plan.bt_dirs == [str(root / "torrents")]
    assert CL._allowed(plan, CL.CleanupItem(str(parts[0]), 5), "parts") is not None, "a forged item cannot reach it"
    assert CL._allowed(plan, CL.CleanupItem(str(parts[2]), 5), "parts") is None
    plain = CL.scan(root, app)
    assert {Path(i.path).name for i in plain.get("parts").items} == {"20240101_1_1.jpg.part", "ep01.mkv.part"}


def test_cleanup_with_a_bt_dir_that_holds_the_download_dir(fresh_appdata, og_tmp):
    """A BT folder above the download dir (D:\\Downloads for D:\\Downloads\\OmniGrab) shuts none of its files out."""
    base, app = og_tmp / "Downloads", og_tmp / "app"
    root = base / "OmniGrab"
    app.mkdir()
    old = _media(root / "x" / "nasa" / "20240101_1_1.jpg.part")
    os.utime(old, (1_000_000_000, 1_000_000_000))
    s = SET.Settings(out_dir=str(root), bt_dir=str(base))
    assert s.bt_skip_dirs() == [str(base)]
    plan = CL.scan(root, app, bt_dirs=s.bt_skip_dirs() + [str(root)])
    assert [Path(i.path).name for i in plan.get("parts").items] == ["20240101_1_1.jpg.part"]
    assert plan.bt_dirs == [] and CL._allowed(plan, CL.CleanupItem(str(old), 5), "parts") is None


def test_the_rescan_and_restore_skip_the_bt_folders(qapp_mod, fresh_appdata, og_tmp):
    from cozone.gui import library_dialog as LD

    root = og_tmp / "dl"
    _media(root / "torrents" / "show" / "ep01.mkv")
    _media(root / "x" / "nasa" / "20240101_123_1.jpg")
    lib = Library(og_tmp / "lib.db")
    try:
        t = LD._ScanThread(lib, str(root), skip=[str(root / "torrents")])
        got = []
        t.done.connect(got.append)
        t.run()                                                         # (the thread's body, here)
        assert got and got[0]["files"] == 1
    finally:
        lib.close()
    assert LD._called(None) == [] and LD._called(lambda: ["a", "", None]) == ["a"]
    assert LD._called(lambda: 1 / 0) == []
    path = SET.app_dir() / "library.db"
    path.write_bytes(b"this is not a database at all " * 200)
    res = userdata.restore_library(path, str(root), lambda p: Library(p), skip=[str(root / "torrents")])
    try:
        assert res["scan"]["files"] == 1 and [r["work_id"] for r in res["lib"].search("", limit=10)] == ["123"]
    finally:
        res["lib"].close()


def test_the_maintenance_scan_gets_the_bt_folders(qapp_mod, fresh_appdata, og_tmp, monkeypatch):
    from cozone.gui import maintenance_dialog as MD

    want = [str(og_tmp / "dl" / "torrents")]
    s = SET.Settings(out_dir=str(og_tmp / "dl"), bt_dir=want[0])
    (og_tmp / "dl").mkdir()
    calls, real = [], CL.scan
    monkeypatch.setattr(MD.C, "scan", lambda *a, **k: calls.append(k) or real(*a, **k))
    dlg = MD.MaintenanceDialog(s, lib=None, sched=None)                  # (it scans once it is up)
    try:
        assert dlg.wait_idle(15)
        assert calls and calls[-1]["bt_dirs"] == want and dlg.plan is not None and dlg.plan.bt_dirs == want
    finally:
        dlg.close()
        dlg.deleteLater()


# ====================================================================== C6 registry, stubs, worker
# Each stub test below belongs to the group that replaces that stub: youtube -> G1, bt -> G2, fetch(refresh) -> G4.
def test_registry_points_at_the_new_engines():
    from cozone.engines import REGISTRY, bt_engine, get_engine

    assert REGISTRY["youtube"] == "youtube_engine:YouTubeEngine"
    assert REGISTRY["bt"] == "bt_engine:BtEngine"                  # (v0.44: revived; the closed gate refuses lookup)
    eng = get_engine("youtube")
    assert isinstance(eng, base.Engine) and eng.name == "youtube"
    with pytest.raises(ER.UnsupportedError, match="未开启"):
        get_engine("bt")
    assert bt_engine.SELFTEST_SIZE == 64 * 1024 * 1024
    assert list(inspect.signature(bt_engine.bt_selftest).parameters) == ["tmp", "size"]
    with pytest.raises(ER.UnsupportedError, match="未开启"):
        bt_engine.bt_selftest(Path("."))


def _stub_error(platform: str) -> PermanentError:
    from cozone.engines import get_engine

    with pytest.raises(PermanentError) as e:
        get_engine(platform).run(TaskSpec(url="u", platform=platform, kind="single", out_dir="."),
                                 Emitter(io.StringIO()))
    return e.value


def test_the_youtube_stub_engine():
    """(G1: the real engine.)  A link of no YouTube video / channel / playlist gets one Chinese PermanentError before
    the solver is looked at or anything is requested; never need_login."""
    from cozone.engines import youtube_engine

    assert not hasattr(youtube_engine, "STUB_TEXT")
    err = _stub_error("youtube")
    assert str(err) == youtube_engine.NOT_A_LINK and not str(err).startswith(IN_DEVELOPMENT)
    assert err.kind == ErrorKind.PERMANENT
    for url in ("https://www.youtube.com/watch?x=1", "https://www.youtube.com/premium",
                "https://www.youtube.com/shorts", "https://www.youtube.com/playlist?list=%%%"):
        with pytest.raises(PermanentError) as e:
            youtube_engine.YouTubeEngine().run(TaskSpec(url=url, platform="youtube", kind="single", out_dir="."),
                                               Emitter(io.StringIO()))
        assert str(e.value) == youtube_engine.NOT_A_LINK, url


def test_the_bt_stub_engine_and_selftest(og_tmp):
    """(v0.26.2: built-in BT download retired.)  The engine is unreachable: get_engine, run and the selftest all
    refuse with the retirement message before any session or directory, and leave nothing behind."""
    from cozone.engines import bt_engine, get_engine

    assert not hasattr(bt_engine, "STUB_TEXT")
    with pytest.raises(ER.UnsupportedError, match="未开启"):
        get_engine("bt")
    with pytest.raises(ER.UnsupportedError, match="未开启"):
        bt_engine.BtEngine().run(TaskSpec(url=MAGNET, platform="bt", kind="single", out_dir=str(og_tmp)),
                                 Emitter(io.StringIO()))
    with pytest.raises(ER.UnsupportedError, match="未开启"):
        bt_engine.bt_selftest(og_tmp, size=4 * 1024 * 1024)
    assert not list(og_tmp.glob("og-bt-selftest-*"))


def _stub_task_errors(monkeypatch, og_tmp, url: str, platform: str) -> list:
    from cozone.core import worker

    monkeypatch.setattr(worker, "_find_ffmpeg", lambda spec: None)
    buf = io.StringIO()
    worker.run_worker(TaskSpec(url=url, platform=platform, kind="single", out_dir=str(og_tmp)), Emitter(buf))
    evs = [parse_line(ln) for ln in buf.getvalue().splitlines()]
    assert evs[-1]["t"] == "done"
    return [e for e in evs if e.get("t") == "error"]


def test_a_youtube_stub_task_ends_permanent_without_a_login(monkeypatch, og_tmp):
    """(G1: the real engine.)  Through run_worker: a YouTube link of kind UNKNOWN without a tab, and a video while
    the JS challenge solver is missing (refused before any request) - permanent, never need_login / need_verify."""
    from cozone.engines import js_runtime, youtube_engine

    err = _stub_task_errors(monkeypatch, og_tmp, "https://www.youtube.com/watch?x=1", "youtube")
    assert len(err) == 1 and err[0]["kind"] == "permanent" and err[0]["msg"] == youtube_engine.NOT_A_LINK
    assert not err[0]["need_login"] and not err[0]["need_verify"]
    monkeypatch.setattr(js_runtime, "runtime_status", lambda: {"runtime": "deno", "version": "", "path": "", "ejs": "",
                                                               "ok": False, "note": js_runtime.MISSING_DENO})
    err = _stub_task_errors(monkeypatch, og_tmp, "https://youtu.be/dQw4w9WgXcQ", "youtube")
    assert len(err) == 1 and err[0]["kind"] == "permanent"
    assert err[0]["msg"].splitlines()[0] == js_runtime.SOLVER_MISSING
    assert not err[0]["need_login"] and not err[0]["need_verify"]


def test_a_bt_stub_task_ends_permanent_without_a_login(monkeypatch, og_tmp, fresh_appdata):
    """(v0.26.2: built-in BT download retired.)  Through run_worker: a magnet task is refused before any engine or
    session - unsupported with the retirement message, never need_login / need_verify, no session is made."""
    from cozone.engines import bt_session

    n = len(bt_session.opened)
    err = _stub_task_errors(monkeypatch, og_tmp, MAGNET, "bt")
    assert len(err) == 1 and err[0]["kind"] == "unsupported" and err[0]["msg"] == BT_REMOVED_MESSAGE
    assert not err[0]["need_login"] and not err[0]["need_verify"]
    assert len(bt_session.opened) == n, "no session was made"
    assert not (og_tmp / "bt").exists()


def _retire_bt_in_child_appdata(appdata: Path) -> None:
    """v0.44: the product default re-enabled BT; these retirement-era child
    contracts verify the closed-gate behaviour, so pin the child's settings."""
    (appdata / "COZONE").mkdir(parents=True, exist_ok=True)
    (appdata / "COZONE" / "settings.json").write_text(
        json.dumps({"bt_enabled": False}), encoding="utf-8")


def _worker(spec: TaskSpec, child_env, appdata: Path, keep_open: bool) -> tuple[int, str]:
    _retire_bt_in_child_appdata(appdata)
    p = subprocess.Popen([sys.executable, "-X", "utf8", "-m", "cozone", "--worker"], cwd=str(ROOT),
                         env=child_env(appdata), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT)
    chunks: list = []
    reader = threading.Thread(target=lambda: chunks.append(p.stdout.read()), daemon=True)
    reader.start()
    try:
        if keep_open:
            p.stdin.write(spec.to_json().encode("utf-8") + b"\n")      # one line, stdin stays open (a long task)
            p.stdin.flush()
        else:
            p.stdin.write(spec.to_json().encode("utf-8"))              # the classic spec: JSON, then EOF
            p.stdin.close()
        rc = p.wait(timeout=120)
    finally:
        if p.poll() is None:
            p.kill()
        reader.join(10)
        if not p.stdin.closed:
            p.stdin.close()
    return rc, b"".join(chunks).decode("utf-8", "replace")


@pytest.mark.parametrize("keep_open", [True, False], ids=["stdin-open", "eof"])
def test_a_real_worker_reads_its_spec_with_os_read(og_tmp, child_env, keep_open):
    """(v0.26.2: the magnet is refused as retired BT before any engine.)  A long task's real ``--worker`` reads its
    spec with os.read - with stdin left open (the old stdin.read() would hang) and with EOF -, ends with the refusal
    and ``done``, exit code 0 (``_hard_exit``), no 「Fatal Python error」."""
    spec = TaskSpec(url="magnet:?xt=urn:btih:xyz&dn=x", platform="bt", kind="single", out_dir=str(og_tmp / "dl"))
    rc, out = _worker(spec, child_env, og_tmp / "appdata", keep_open)
    evs = [parse_line(ln) for ln in out.splitlines() if ln.strip()]
    err = [e for e in evs if e.get("t") == "error"]
    assert rc == 0 and "Fatal Python error" not in out, out[-3000:]
    assert len(err) == 1 and err[0]["kind"] == "unsupported" and err[0]["msg"] == BT_REMOVED_MESSAGE, out[-3000:]
    assert not err[0]["need_login"] and evs[-1].get("t") == "done"
    assert not (og_tmp / "dl").exists(), "the refused worker creates no download directory"


def test_read_spec_stops_at_a_whole_json_line(monkeypatch):
    from cozone.core import worker_proc as WP

    def feed(*parts: bytes):
        data = list(parts)
        monkeypatch.setattr(WP.os, "read", lambda fd, n: data.pop(0) if data else b"")

    spec = TaskSpec(url=MAGNET, platform="bt", kind="single", out_dir="D:\\dl\\bt")
    j = spec.to_json().encode("utf-8")
    feed(j[:10], j[10:] + b"\n" + b'{"op": "stop"}\n')
    assert WP.read_spec() == spec.to_json() and WP.stdin_rest == b'{"op": "stop"}\n'
    feed(b"\xef\xbb\xbf" + j)                                           # (a BOM and no newline: up to EOF)
    assert WP.read_spec() == spec.to_json()
    pretty = json.dumps(json.loads(j), indent=1).encode("utf-8")        # (newlines inside the object)
    feed(pretty + b"\n", b"tail")
    assert json.loads(WP.read_spec()) == json.loads(j) and WP.stdin_rest == b""

    def boom(fd, n):
        raise OSError(9, "bad file descriptor")

    monkeypatch.setattr(WP.os, "read", boom)
    assert WP.read_spec() == ""


# ====================================================================== C6 js_runtime
@native_deps.requires_deno_ejs
def test_js_runtime_status_from_source_starts_no_process(monkeypatch):
    import yt_dlp.utils._jsruntime  # noqa: F401  (yt-dlp subclasses subprocess.Popen when it is first imported)
    import yt_dlp_ejs

    from cozone.engines import js_runtime as JR

    def no_process(*a, **k):
        raise AssertionError("runtime_status started a process")

    monkeypatch.setattr(subprocess, "Popen", no_process)
    st = JR.runtime_status()
    assert set(st) == {"runtime", "version", "path", "ejs", "ok", "note"}
    assert st["runtime"] == "deno" and Path(st["path"]) == native_deps.deno_exe()
    assert st["version"] == importlib.metadata.version("deno") and st["ejs"] == yt_dlp_ejs.version
    assert st["ok"] is True and st["note"] == ""
    assert JR.deno_problem(st["version"]) == "" and JR.ejs_problem() == ""      # (the version minimum, the hashes)


def test_js_runtime_frozen_layout_and_what_is_missing(monkeypatch, og_tmp, fresh_appdata):
    """(G1: the real checks.)  The ejs scripts must have the major.minor yt-dlp pairs with and the hashes it checks;
    a deno older than the running yt-dlp's minimum is no solver either."""
    from yt_dlp.extractor.youtube.jsc._builtin.vendor import _info as vendor_info

    from cozone.engines import js_runtime as JR

    internal = og_tmp / "_internal"
    (internal / "deno").mkdir(parents=True)
    (internal / "deno" / "deno.exe").write_bytes(b"MZ")
    (internal / "deno" / "VERSION").write_text("2.9.8\n", "utf-8")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(internal), raising=False)
    scripts = {"core": "var jsc = 1;", "lib": "var lib = {};"}
    solver = types.SimpleNamespace(core=lambda: scripts["core"], lib=lambda: scripts["lib"])
    pkg = types.SimpleNamespace(version=vendor_info.VERSION, yt=types.SimpleNamespace(solver=solver))
    monkeypatch.setitem(sys.modules, "yt_dlp_ejs", pkg)
    monkeypatch.setitem(sys.modules, "yt_dlp_ejs.yt", pkg.yt)
    monkeypatch.setitem(sys.modules, "yt_dlp_ejs.yt.solver", solver)
    for fn, name in JR.EJS_SCRIPTS:
        monkeypatch.setitem(vendor_info.HASHES, name, hashlib.sha3_512(scripts[fn].encode()).hexdigest())
    st = JR.runtime_status()
    assert (st["path"], st["version"], st["ejs"], st["ok"], st["note"]) == (
        str(internal / "deno" / "deno.exe"), "2.9.8", vendor_info.VERSION, True, "")
    scripts["lib"] = "var lib = {tampered: 1};"
    assert JR.runtime_status()["note"] == f"{JR.BROKEN_EJS}，{JR.REINSTALL}"
    scripts["lib"] = "var lib = {};"
    (internal / "deno" / "VERSION").write_text("2.0.0", "utf-8")
    assert JR.runtime_status()["ok"] is False and "deno 2.0.0 太旧" in JR.runtime_status()["note"]
    (internal / "deno" / "VERSION").write_text("2.9.8\n", "utf-8")
    params = JR.ytdlp_params()
    assert params == {"js_runtimes": {"deno": {"path": str(internal / "deno" / "deno.exe")}}, "remote_components": [],
                      "cachedir": str(fresh_appdata / "cache" / "yt-dlp")}
    (internal / "deno" / "deno.exe").unlink()
    monkeypatch.setitem(sys.modules, "yt_dlp_ejs", None)                # (import fails)
    st = JR.runtime_status()
    assert (st["path"], st["version"], st["ejs"], st["ok"]) == ("", "", "", False)
    assert JR.MISSING_DENO in st["note"] and JR.MISSING_EJS in st["note"] and st["note"].endswith(JR.REINSTALL)
    assert JR.ytdlp_params()["js_runtimes"] == {"deno": {"path": ""}}


# ====================================================================== C6 bt_session's loopback rule
LOOP = dict(listen="127.0.0.1:0", outgoing="127.0.0.1", dht=False, lsd=False, upnp=False, natpmp=False)


def test_the_loopback_rule():
    from cozone.engines import bt_session as B

    on = {B.LOOPBACK_ENV: "1"}
    B.check_session(**LOOP, endpoints=["udp://127.0.0.1:6969/announce", "127.0.0.1:6881", "http://127.0.0.1:8/x"],
                    env=on)
    bad = [dict(listen="0.0.0.0:6881"), dict(listen="[::]:0"), dict(outgoing=""), dict(outgoing="192.168.1.2"),
           dict(dht=True), dict(lsd=True), dict(upnp=True), dict(natpmp=True),
           dict(bootstrap=["router.bittorrent.com:6881"]), dict(endpoints=["udp://tracker.opentrackr.org:1337/a"]),
           dict(endpoints=["[::1]:6881"]), dict(endpoints=["localhost:1"]), dict(endpoints=["10.0.0.2:6881"])]
    for change in bad:
        with pytest.raises(B.LoopbackRefused):
            B.check_session(**{**LOOP, **change}, env=on)
    with pytest.raises(B.LoopbackRefused, match="PYTEST_CURRENT_TEST"):
        B.check_session(**LOOP, env={"PYTEST_CURRENT_TEST": "t"})
    B.check_session(listen="0.0.0.0:6881", outgoing="", dht=True, lsd=True, upnp=True, natpmp=True, env={})
    assert B.loopback_forced(on) and not B.loopback_forced({}) and B.loopback_forced()      # (conftest's switch)
    assert [B.endpoint_host(e) for e in ("udp://H:1/a", "h:1", "[::1]:2", "h", "")] == ["h", "h", "::1", "h", ""]


def test_a_child_of_the_suite_without_the_switch_gets_no_session(child_env):
    code = ("from cozone.engines import bt_session as B\n"
            "try:\n"
            "    B.check_session(listen='127.0.0.1:0', outgoing='127.0.0.1', dht=False, lsd=False, upnp=False,"
            " natpmp=False)\n"
            "    print('allowed')\n"
            "except B.LoopbackRefused as e:\n"
            "    print('refused', e)\n")
    env = child_env()
    assert env.get("PYTEST_CURRENT_TEST") and env.pop("OG_BT_LOOPBACK") == "1"
    for e, want in ((env, "refused"), (child_env(), "allowed")):
        p = subprocess.run([sys.executable, "-X", "utf8", "-c", code], env=e, capture_output=True, timeout=60,
                           cwd=str(ROOT))
        assert p.stdout.decode("utf-8", "replace").split()[:1] == [want], p.stdout + p.stderr


# ====================================================================== C6 bt_storage
def test_bt_storage_lists_partials_and_task_paths(fresh_appdata, og_tmp):
    from cozone.engines import bt_storage as BS

    r1, r2 = og_tmp / "dl" / "bt", og_tmp / "torrents"
    a, b, v2 = IDENT, "b" * 40, "m" + "cd" * 32
    pa = Path(TM.incomplete_dir(r1, a))
    _media(pa / "show" / "ep01.mkv")                                    # (7 bytes)
    pb = Path(TM.incomplete_dir(r1, b))
    _media(pb / "x.bin")
    pv = Path(TM.incomplete_dir(r2, v2))
    pv.mkdir(parents=True)
    (r1 / ".incomplete" / "not-a-hash").mkdir()
    TM.save_state(b, root=str(r1), incomplete=str(pb))
    got = BS.list_partials([r1, r2, r1, "", og_tmp / "missing"], {a: "task1", "junk": "t"})
    assert [(Path(d["path"]), d["hash"], d["size"], d["task_id"]) for d in got] == sorted([
        (pa, a, 7, "task1"), (pb, b, 7, None), (pv, v2[:16], 0, None)], key=lambda t: str(t[0]).lower())
    assert all(set(d) == {"path", "hash", "size", "disk", "task_id"} and 0 <= d["disk"] for d in got), \
        "(G2) disk = what the files take on the drive (a sparse file only its written parts)"
    TM.save_state(a, root=str(r1))
    assert BS.task_paths(a) == [pa] and BS.task_paths(b) == [pb]
    assert BS.task_paths(v2) == [] and BS.task_paths("../x") == []
    assert pa.is_dir() and pb.is_dir(), "nothing is moved or deleted"
    (r1 / "show").mkdir()                                              # (G2) the finished folder, once moved
    TM.save_state(a, final="show")
    assert BS.task_paths(a) == [pa, r1 / "show"]


# ====================================================================== C6 the fetch hook, colours
def test_fetch_takes_refresh_and_calls_it_once_on_a_refused_link(og_tmp, monkeypatch):
    """C6 (G4): ``refresh`` defaults to None; in dry-run it is never called and nothing is written; a refused link
    (403) gets exactly one ``refresh()`` and the file comes from the fresh link (the rest: test_downloader_v014)."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    sig = inspect.signature(base.MediaDownloader.fetch)
    assert list(sig.parameters) == ["self", "url", "path", "headers", "size", "refresh"]
    assert sig.parameters["refresh"].default is None
    spec = TaskSpec(url="u", platform="x", kind="single", out_dir=str(og_tmp), options=TaskOptions(dry_run=True))
    dl = base.MediaDownloader(spec, Emitter(io.StringIO()))
    try:
        dl.fetch("https://127.0.0.1:9/x.jpg", og_tmp / "x.jpg", refresh=lambda: pytest.fail("refresh was called"))
    finally:
        dl.pool.shutdown(wait=True)
    assert not (og_tmp / "x.jpg").exists()
    body = b"\xff\xd8" + b"y" * 5000

    class H(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            ok = self.path == "/new"
            self.send_response(200 if ok else 403)
            self.send_header("Content-Length", str(len(body) if ok else 0))
            self.end_headers()
            if ok:
                self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(base, "DRY_RUN", False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    calls: list = []
    spec = TaskSpec(url="u", platform="youtube", kind="single", out_dir=str(og_tmp),
                    options=TaskOptions(file_workers=1, chunks=1, timeout=5))
    dl = base.MediaDownloader(spec, Emitter(io.StringIO()))
    port = srv.server_address[1]
    try:
        dl.fetch(f"http://127.0.0.1:{port}/old", og_tmp / "y.jpg",
                 refresh=lambda: calls.append(1) or f"http://127.0.0.1:{port}/new")
    finally:
        dl.pool.shutdown(wait=True)
        srv.shutdown()
    assert calls == [1] and (og_tmp / "y.jpg").read_bytes() == body


def test_youtube_and_bt_colours(qapp_mod):
    from PySide6.QtGui import QPalette
    from PySide6.QtWidgets import QApplication

    from cozone.gui import app as A
    from cozone.gui.task_model import PLATFORM_COLORS, platform_color

    # v0.18 (declared v018-semantic-colors): their tokens, as (light, dark)
    assert A.SEMANTIC_COLORS["youtube"] == ("#c42b1c", "#ff6b5e") and A.SEMANTIC_COLORS["bt"] == ("#6a7700", "#c9d65a")
    assert PLATFORM_COLORS["youtube"] == "youtube" and PLATFORM_COLORS["bt"] == "bt"
    try:
        for theme in ("light", "dark"):
            A.apply_theme(theme)
            pal = QApplication.instance().palette()
            for p in ("youtube", "bt"):
                c = A.ui_color(p)
                assert c.isValid() and platform_color(p) == c
                for role in (QPalette.Window, QPalette.Base, QPalette.AlternateBase):
                    assert A.contrast(c, pal.color(role)) >= 3.0, (theme, p, role)
    finally:
        A.apply_theme("light")


# ====================================================================== C2 the transfer event
MB, GIB = 1024 * 1024, 1024 ** 3
MAGNET2 = "magnet:?xt=urn:btih:" + "d" * 40 + "&dn=other"
MAGNET3 = "magnet:?xt=urn:btih:" + "e" * 40 + "&dn=third"


class _Clock:
    """``time`` of core/events.py with a hand-set monotonic clock."""

    def __init__(self):
        self.t = 1000.0

    def monotonic(self) -> float:
        return self.t

    def __getattr__(self, name):
        return getattr(time, name)


def _events(buf: io.StringIO) -> list[dict]:
    return [parse_line(ln) for ln in buf.getvalue().splitlines() if ln.strip()]


def _xfer(em: Emitter, state: str = "downloading", done: int = 1, **kw) -> bool:
    args = dict(name="show", folder="D:\\dl\\bt\\.incomplete\\" + IDENT[:16], state=state, done=done, total=10 * MB,
                got=done, down=5 * MB, up=1024, uploaded=2048, peers=7, seeds=3, eta=12.5, files=4, hint="")
    args.update(kw)
    return em.transfer(**args)


def test_transfer_event_fields_and_pace(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(EV, "time", clock)
    buf = io.StringIO()
    em = Emitter(buf)
    assert list(inspect.signature(Emitter.transfer).parameters) == [
        "self", "name", "folder", "state", "done", "total", "got", "down", "up", "uploaded", "peers", "seeds", "eta",
        "files", "hint"]
    assert inspect.signature(Emitter.transfer).parameters["hint"].default == ""
    assert _xfer(em, done=MB)
    ev = _events(buf)[-1]
    assert ev == {"t": "transfer", "name": "show", "folder": "D:\\dl\\bt\\.incomplete\\" + IDENT[:16],
                  "state": "downloading", "done": MB, "total": 10 * MB, "got": MB, "down": 5 * MB, "up": 1024,
                  "uploaded": 2048, "peers": 7, "seeds": 3, "eta": 12, "files": 4, "hint": ""}
    clock.t += 0.5
    assert not _xfer(em, done=2 * MB), "at most one event a second"
    clock.t += 0.5
    assert _xfer(em, done=3 * MB)
    clock.t += 0.2
    assert _xfer(em, state="moving", done=3 * MB), "a new state goes at once"
    clock.t += 1.5
    assert not _xfer(em, state="moving", done=3 * MB), "nothing changed: no event"
    clock.t += 28.5
    assert _xfer(em, state="moving", done=3 * MB), "... but one every 30 s (the watchdog's heartbeat)"
    clock.t += 1.0
    assert _xfer(em, state="moving", done=-5, total="junk", got=None, down=float("nan"), up=-1, eta=None,
                 folder="\\\\?\\D:\\dl\\bt\\show", peers="x", hint=None)
    ev = _events(buf)[-1]
    assert (ev["done"], ev["total"], ev["got"], ev["down"], ev["up"], ev["eta"], ev["peers"], ev["hint"]) == (
        0, 0, 0, 0, 0, None, 0, "")
    assert ev["folder"] == "D:\\dl\\bt\\show", "no extended-length prefix"
    assert [e["state"] for e in _events(buf)] == ["downloading", "downloading", "moving", "moving", "moving"]
    assert EV.TRANSFER_STATES == ("metadata", "checking", "downloading", "stalled", "moving", "finished")
    assert (EV.TRANSFER_EVERY, EV.TRANSFER_HEARTBEAT) == (1.0, 30.0)


def test_done_stopped_and_the_rate_waits(bare):
    buf = io.StringIO()
    em = Emitter(buf)
    em.done()
    em.done(stopped=True)
    em.rate_cut("截断")
    em.rate_cut("截断", wait=3600)
    em.rate_cut("截断", wait=10 ** 9)
    em.rate_wait(90, "YouTube 请稍后再试")
    em.rate_wait(-3)
    evs = _events(buf)
    assert evs[0] == {"t": "done", "ok": 0, "skip": 0, "fail": 0, "incomplete": False}, "v0.13's done as it was"
    assert evs[1] == {"t": "done", "ok": 0, "skip": 0, "fail": 0, "incomplete": False, "stopped": True}
    assert evs[2] == {"t": "rate_limited", "wait": EV.RATE_CUT_WAIT, "msg": "截断", "cut": True}
    assert evs[3]["wait"] == 3600.0 and evs[4]["wait"] == EV.RATE_WAIT_MAX == TS.RATE_WAIT_MAX == 6 * 3600.0
    assert evs[5] == {"t": "rate_limited", "wait": 90.0, "msg": "YouTube 请稍后再试"} and evs[6]["wait"] == 1.0
    # the scheduler's existing branches: a rate_wait cools the platform down for its wait (cut=False), at most 6 h
    st = bare.add(TaskSpec(url="https://www.youtube.com/@x", platform="youtube", kind="profile", out_dir="."))
    bare.clock = lambda: 1_800_000_000.0
    bare._rate_limit_wait(st, evs[5]["wait"], evs[5]["msg"], cut=bool(evs[5].get("cut")))
    assert bare.cooldown_until == {"youtube": 1_800_000_090.0} and st.message.startswith("限流等待至 ")
    bare._rate_limit_wait(st, evs[3]["wait"], "截断", cut=True)
    assert bare.cooldown_until == {"youtube": 1_800_003_600.0}
    assert st.message == "平台限流：列表被截断，1 小时内不再启动 YouTube 的新任务", "(G1's text for an hour)"
    assert [S._wait_text(w) for w in (120, 90, 3600, 7200, 5400)] == ["2 分钟", "90 秒", "1 小时", "2 小时", "90 分钟"]


def test_control_and_stop_requested():
    assert issubclass(EV.StopRequested, BaseException) and not issubclass(EV.StopRequested, Exception)
    em = Emitter(io.StringIO())
    c = em.control
    assert em.side().control is c, "a side emitter shares the channel"
    assert not c.stopped and c.get() is None and c.wait(0.01) is False
    c.check()
    c.put({"op": "files", "x": 1})
    c.put("junk")
    assert not c.stopped
    c.put({"op": "stop", "why": "pause"})
    c.put({"op": "stop", "why": "exit"})
    assert c.stopped and c.why == "pause" and c.wait(0) is True, "the first stop's reason"
    assert [c.get(), c.get(), c.get(), c.get()] == [
        {"op": "files", "x": 1}, {"op": "stop", "why": "pause"}, {"op": "stop", "why": "exit"}, None]
    with pytest.raises(EV.StopRequested) as e:
        c.check()
    assert e.value.why == "pause"
    assert EV.STOP_WHYS == ("pause", "cancel", "exit", "restart") and set(EV.STOP_LABELS) == set(EV.STOP_WHYS)


def _long_task(sched, url: str = MAGNET, out=".", **opts) -> TS.TaskState:
    """(v0.26.2: built-in BT download retired.)  A historical BT row: ``restore`` takes it read-only (retired to
    FAILED with the removal note), then it is put back RUNNING by hand - the stop / finish / transfer / watchdog
    seams still operate on such a row; nothing new can be added or started."""
    spec = TaskSpec(url=url, platform="bt", kind="single", out_dir=str(out), options=TaskOptions(**opts))
    st = sched.restore(TS.TaskState(spec, status=S.RUNNING))
    st.status, st.message = S.RUNNING, ""
    st.error_kind, st.error_reason = "", ""
    return st


class _ScriptProc:
    """The worker of a scripted attempt (``_script``): it has finished by the time its events are read."""

    pid = 0
    returncode = 0

    def poll(self):
        return 0

    def wait(self, timeout=None):
        return 0


def _script(monkeypatch, events: list) -> None:
    """``Scheduler._run`` without a process: its worker 'prints' ``events`` (as the finish driver of the gate does)."""
    monkeypatch.setattr(S, "spawn_worker", lambda job=None: _ScriptProc())
    monkeypatch.setattr(S, "feed_spec", lambda proc, spec: None)
    monkeypatch.setattr(S, "iter_events", lambda proc: iter([dict(e) for e in events]))


@pytest.fixture
def no_dns(monkeypatch):
    """The network gate's probe answers without a name lookup (a BT task's probe host is router.bittorrent.com)."""
    monkeypatch.setattr(S, "net_reachable", lambda target: True)


@pytest.fixture
def bare(monkeypatch, fresh_appdata, no_dns):
    """A Scheduler without its loop thread (``_tick`` / ``_run`` / ``_finish`` driven by hand); kills are recorded."""
    monkeypatch.setattr(S.Scheduler, "_loop", lambda self: None)
    killed: list = []
    monkeypatch.setattr(S, "_kill_tree", lambda proc: killed.append(proc))
    changes: list = []
    s = S.Scheduler(lambda: (6, {"bt": 2}), changes.append, auto_retry=lambda: 0)
    s.killed, s.changes = killed, changes
    yield s
    s.shutdown()


def test_transfer_fields_bytes_folder_and_snapshot(bare):
    st = _long_task(bare)
    st.status = S.RUNNING
    st.message = "开始"
    base = {"t": "transfer", "name": "show", "folder": "D:\\dl\\bt\\.incomplete\\" + IDENT[:16], "state": "metadata",
            "done": 0, "total": 0, "got": 0, "down": 0, "up": 0, "uploaded": 0, "peers": 2, "seeds": 0, "eta": None,
            "files": 0, "hint": ""}
    bare._track_transfer(st, base)
    assert st.xfer == {"name": "show", "state": "metadata", "done": 0, "total": 0, "uploaded": 0, "files": 0}
    assert st.folder == base["folder"] and st.message == "开始", "the folder from the event, never the message"
    assert st.progress() == 0.0
    for i, got in enumerate([100 * MB, 200 * MB, 199 * MB, 210 * MB]):
        bare._track_transfer(st, {**base, "state": "downloading", "done": got, "total": 400 * MB, "got": got,
                                  "down": 8 * MB, "up": 512 * 1024, "uploaded": i, "files": 12, "eta": 30 + i})
    assert st.bytes_done == 210 * MB, "a counter that went back never counts the same bytes twice"
    assert (st.xfer_state, st.xfer_done, st.xfer_total, st.xfer_files, st.xfer_eta) == (
        "downloading", 210 * MB, 400 * MB, 12, 33)
    assert st.xfer == {"name": "show", "state": "downloading", "done": 100 * MB, "total": 400 * MB, "uploaded": 0,
                       "files": 12}, "the snapshot changes at a new state only (the saved file stays quiet)"
    assert st.message == "开始" and st.progress() == 210 / 400 and st.display_progress() == st.progress()
    assert st.current_speed() == 8 * MB and st.current_up_speed() == 512 * 1024
    web = bare.add(TaskSpec(url="https://space.bilibili.com/1", platform="bilibili", kind="profile", out_dir="."))
    web.status, web.speed, web.last_bytes_at = S.RUNNING, 3 * MB, time.monotonic()
    assert bare.total_speed() == 11 * MB and bare.total_up_speed() == 512 * 1024
    st.xfer_at = time.monotonic() - TS.XFER_SPEED_WINDOW - 0.5
    assert st.current_speed() == 0.0 and st.current_up_speed() == 0.0 and bare.total_speed() == 3 * MB
    assert web.current_up_speed() == 0.0
    # the attempt ends (here: paused): the snapshot as it is now, no rates any more
    st.pausing = True
    bare._finish(st, [], False)
    assert st.status == S.PAUSED and st.xfer == {"name": "show", "state": "downloading", "done": 210 * MB,
                                                 "total": 400 * MB, "uploaded": 3, "files": 12}
    assert (st.xfer_down, st.xfer_up, st.xfer_peers, st.xfer_eta, st.xfer_at) == (0.0, 0.0, 0, None, 0.0)
    assert st.progress() == 210 / 400, "a paused torrent keeps its share"


def test_a_long_tasks_file_events_never_move_its_folder(bare, monkeypatch, og_tmp):
    """(v0.26.2: built-in BT download retired.)  A historical BT row is retired by ``_run`` before any worker or
    event - its folder is never moved by file events any more; a web task's folder is still its last file's."""
    root = og_tmp / "bt"
    tail = {"down": 0, "up": 0, "uploaded": 0, "peers": 0, "seeds": 0, "eta": None, "files": 2, "hint": ""}
    evs = [{"t": "transfer", "name": "show", "folder": str(root / ".incomplete" / IDENT[:16]), "state": "moving",
            "done": 9, "total": 9, "got": 9, **tail},
           {"t": "transfer", "name": "show", "folder": str(root / "show"), "state": "finished", "done": 9, "total": 9,
            "got": 9, **tail},
           {"t": "file", "status": "ok", "path": str(root / "show" / "b.mkv"), "msg": ""},
           {"t": "file", "status": "ok", "path": str(root / "show" / "sub" / "a.mkv"), "msg": ""},
           {"t": "done", "ok": 2, "skip": 0, "fail": 0, "incomplete": False}]
    _script(monkeypatch, evs)
    seen: list = []
    bare.on_file = lambda t, s, p: seen.append(p)
    st = _long_task(bare, out=root)
    st.folder = str(root / ".incomplete" / IDENT[:16])
    bare._run(st)
    assert st.status == S.FAILED and st.message == BT_REMOVED_MESSAGE and st.error_reason == "bt_removed"
    assert st.folder == str(root / ".incomplete" / IDENT[:16]) and seen == [], "no worker ran, no file was indexed"
    assert not root.exists(), "the retired attempt creates no download directory"
    web = bare.add(TaskSpec(url="https://space.bilibili.com/1", platform="bilibili", kind="profile", out_dir="."))
    web.status = S.RUNNING
    _script(monkeypatch, evs[2:])
    bare._run(web)
    assert web.folder == str(root / "show" / "sub"), "another task's folder is its last file's, as before"


def test_display_progress_counts_the_running_files_share():
    st = TS.TaskState(TaskSpec(url="https://www.youtube.com/watch?v=dQw4w9WgXcQ", platform="youtube", kind="single",
                               out_dir="."))
    assert st.display_progress() == st.progress() == 0.0
    st.status, st.total = S.RUNNING, 1
    st.cur_name, st.cur_done, st.cur_total = "v.mp4", 300 * MB, 1200 * MB
    assert st.progress() == 0.0 and st.display_progress() == 0.25, "one big video no longer sits at 0 %"
    st.total, st.ok = 4, 2
    assert st.progress() == 0.5 and st.display_progress() == (2 + 0.25) / 4
    # (v0.14 review core-4: a file that came through holds just below a whole one until its file event - it fell back
    # to 0.5 here, a single video to 0 % at each stream's end and during the merge - and the bar never goes back)
    st.cur_done = st.cur_total
    assert st.display_progress() == (2 + TS.SHARE_MAX) / 4, "a finished file counts once (its file event)"
    st.cur_total = None
    assert st.display_progress() == (2 + TS.SHARE_MAX) / 4
    st.ok = 3
    assert st.display_progress() == 0.75
    st.status = S.DONE
    assert st.display_progress() == st.progress() == 1.0
    st.status, st.xfer_done, st.xfer_total = S.RUNNING, 30, 120
    assert st.display_progress() == st.progress() == 0.25, "a transfer task: by bytes"


def test_size_text_no_login_and_the_probe_hosts():
    assert [TS.size_text(n) for n in (0, 512, 12 * 1024, 180 * MB, int(23.4 * GIB), 2 * GIB, None, "x")] == [
        "0 MB", "1 KB", "12 KB", "180 MB", "23.4 GB", "2 GB", "0 MB", "0 MB"]
    from tests.test_contracts_v017_platforms import declared_append      # (v0.17: the new platforms have no login)

    declared_append(["youtube", "bt"], [p.value for p in Platform if TS.no_login(p.value)])
    assert not TS.no_login("") and not TS.no_login(None) and not TS.no_login("unknown") and not TS.no_login("x")
    assert TS.NET_PROBE_HOSTS["youtube"] == "www.youtube.com" and TS.NET_PROBE_HOSTS["bt"] == "router.bittorrent.com"
    assert TS.net_target("bt") == ("dns", "router.bittorrent.com")
    assert TS.net_target("youtube", "") == ("dns", "www.youtube.com")
    # (v0.17: 其他网站 is many sites - it has no host whose lookup would say the network is back)
    assert set(TS.NET_PROBE_HOSTS) == (set(SET.PLATFORMS) | {"bt"}) - {"sites"}


def test_the_xfer_snapshot_in_tasks_json():
    web = TS.TaskState(TaskSpec(url="https://x.com/nasa", platform="x", kind="profile", out_dir="D:\\dl"))
    assert "xfer" not in web.to_dict(), "an old-platform task's entry stays v0.13's"
    st = TS.TaskState(TaskSpec(url=MAGNET, platform="bt", kind="single", out_dir="D:\\dl\\bt"), status=S.PAUSED)
    st.xfer = {"name": "show", "state": "downloading", "done": 3 * GIB, "total": 12 * GIB, "uploaded": 5 * MB,
               "files": 12}
    st.xfer_done = 4 * GIB                                  # (live numbers newer than the snapshot are not saved)
    d = json.loads(json.dumps(st.to_dict()))
    assert d["xfer"] == st.xfer
    back = TS.TaskState.from_dict(d)
    assert back.status == S.PAUSED and back.xfer == st.xfer and back.progress() == 0.25
    assert (back.xfer_name, back.xfer_state, back.xfer_total, back.xfer_uploaded, back.xfer_files) == (
        "show", "downloading", 12 * GIB, 5 * MB, 12)
    d["status"] = S.RUNNING                                 # (the app was killed while it ran)
    back = TS.TaskState.from_dict(d)
    assert back.status == S.QUEUED and back.xfer == st.xfer and back.progress() == 0.25
    junk = TS.TaskState.from_dict({**d, "xfer": {"name": 3, "state": "seeding", "done": -1, "total": "12",
                                                 "uploaded": True, "files": None, "extra": 1}})
    assert junk.xfer == {"name": "", "state": "", "done": 0, "total": 12, "uploaded": 0, "files": 0}
    for bad in ([], "x", {"name": ""}, None):
        b = TS.TaskState.from_dict({**d, "xfer": bad})
        assert b.xfer == {} and "xfer" not in b.to_dict()
    assert TS.XFER_FIELDS == ("name", "state", "done", "total", "uploaded", "files")


def test_v013_reads_the_xfer_snapshot(og_tmp, fresh_appdata, child_env):
    old = _v013_tree()
    work = og_tmp / "w"
    work.mkdir()
    st = TS.TaskState(TaskSpec(url=MAGNET, platform="bt", kind="single", out_dir=str(og_tmp / "dl" / "bt"),
                               id="t14x", options=TaskOptions(bt={"files": [1]})), status=S.PAUSED,
                      message=S.PAUSED_NOTE)
    st.xfer = {"name": "show", "state": "downloading", "done": 7, "total": 9, "uploaded": 1, "files": 2}
    (work / "tasks14.json").write_text(json.dumps([st.to_dict()], ensure_ascii=False), "utf-8")
    got = _run_child(old, "read", work, og_tmp / "app13", child_env)
    (t,) = got["tasks"]
    assert t["status"] == S.PAUSED and t["message"] == S.PAUSED_NOTE and "xfer" not in t, "v0.13 drops it quietly"
    assert t["spec"]["url"] == MAGNET and t["spec"]["id"] == "t14x" and "bt" not in t["spec"]["options"]


# ====================================================================== C3 the control channel
class _Stdin:
    def __init__(self):
        self.data, self.closed, self.flushed = b"", False, 0

    def write(self, b: bytes) -> int:
        if self.closed:
            raise ValueError("write to closed file")
        self.data += b
        return len(b)

    def flush(self) -> None:
        self.flushed += 1

    def close(self) -> None:
        self.closed = True


def test_feed_spec_keeps_a_long_tasks_stdin_open():
    web = types.SimpleNamespace(stdin=_Stdin())
    x = TaskSpec(url="https://x.com/nasa", platform="x", kind="profile", out_dir="D:\\dl")
    WP.feed_spec(web, x)
    assert web.stdin.data == x.to_json().encode("utf-8") and web.stdin.closed, "v0.13's way: JSON, then EOF"
    assert not WP.send_control(web, {"op": "stop", "why": "pause"}), "(a closed stdin takes no control line)"
    bt = types.SimpleNamespace(stdin=_Stdin())
    spec = TaskSpec(url=MAGNET, platform="bt", kind="single", out_dir="D:\\dl\\bt")
    WP.feed_spec(bt, spec)
    assert bt.stdin.data == spec.to_json().encode("utf-8") + b"\n" and not bt.stdin.closed and bt.stdin.flushed
    assert WP.send_control(bt, {"op": "stop", "why": "pause"})
    assert bt.stdin.data.endswith(b'\n{"op": "stop", "why": "pause"}\n')
    WP.close_control(bt)
    assert bt.stdin.closed and not WP.send_control(bt, {"op": "stop"})
    WP.close_control(bt)
    WP.close_control(types.SimpleNamespace())                          # (a proc without stdin)
    assert not WP.send_control(types.SimpleNamespace(stdin=None), {"op": "stop"})


def test_the_control_reader_uses_os_read_and_stops_at_eof(monkeypatch):
    r, w = os.pipe()
    em = Emitter(io.StringIO())
    monkeypatch.setattr(WP, "stdin_rest", b'{"op": "stop", "why": "pause"}\n{"op": "par')
    t = WP.start_control(em, r)
    try:
        assert WP.stdin_rest == b"", "the reader took what read_spec read past the spec"
        os.write(w, b'tial"}\nnot json\n\n[1, 2]\n')
        assert em.control.wait(5) and em.control.why == "pause"
        os.write(w, b'{"op": "stop", "why": "exit"}')                    # (no newline: taken at EOF)
    finally:
        os.close(w)
    t.join(5)
    assert not t.is_alive() and t.daemon
    ops = []
    while (op := em.control.get()) is not None:
        ops.append(op)
    assert ops == [{"op": "stop", "why": "pause"}, {"op": "partial"}, {"op": "stop", "why": "exit"},
                   {"op": "stop", "why": "exit", "eof": True}], "EOF: the scheduler is gone, a stop"
    os.close(r)
    tree = ast.parse(inspect.getsource(WP))
    reads = [n for n in ast.walk(tree) if isinstance(n, ast.Attribute) and n.attr == "read"
             and isinstance(n.value, ast.Name) and n.value.id == "os"]
    stdin = [n for n in ast.walk(tree) if isinstance(n, ast.Attribute) and n.attr in ("stdin", "__stdin__")
             and isinstance(n.value, ast.Name) and n.value.id == "sys"]
    lines = [n for n in ast.walk(tree) if isinstance(n, ast.Attribute) and n.attr == "readline"]
    assert len(reads) == 2 and not stdin and not lines, "fd 0 is read with os.read only (read_spec, start_control)"


def test_the_fake_long_engine_needs_both_switches(monkeypatch):
    """(v0.26.2: built-in BT download retired.)  The test-only fake long engine refuses every BT / magnet spec before
    the switches are even looked at, and no web platform can reach it (LONG_PLATFORMS is historical only)."""
    spec = TaskSpec(url=MAGNET, platform="bt", kind="single", out_dir=".")
    web = TaskSpec(url="https://x.com/a", platform="x", kind="profile", out_dir=".")
    monkeypatch.delenv(WK.FAKE_LONG_ENV, raising=False)
    with pytest.raises(ER.UnsupportedError, match="未开启"):
        WK.fake_long_engine(spec)
    assert WK.fake_long_engine(web) is None, "no switch, no web long task"
    monkeypatch.setenv(WK.FAKE_LONG_ENV, "{}")
    with pytest.raises(ER.UnsupportedError, match="未开启"):
        WK.fake_long_engine(spec)
    assert WK.fake_long_engine(web) is None, "the switches cannot make a web platform a long task"
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    with pytest.raises(ER.UnsupportedError, match="未开启"):
        WK.fake_long_engine(spec)
    monkeypatch.delattr(sys, "frozen")
    monkeypatch.delenv("PYTEST_CURRENT_TEST")
    with pytest.raises(ER.UnsupportedError, match="未开启"):
        WK.fake_long_engine(spec)
    assert LONG_PLATFORMS == ("bt",), "the long-task machinery is kept for historical rows only"


# what the windowed exe starts with (sys.stdin / stdout / stderr None): _ensure_stdio opens fd 0 / 1 / 2
_FROZEN_LIKE = (
    "import os, sys, runpy, atexit, json\n"
    "sys.stdin = sys.__stdin__ = None\n"
    "sys.stdout = sys.__stdout__ = None\n"
    "sys.stderr = sys.__stderr__ = None\n"
    "def tell():\n"
    "    msg = 'STDIN ' + type(sys.stdin).__name__\n"
    "    os.write(1, ('@@OG ' + json.dumps({'t': 'log', 'level': 'debug', 'msg': msg}) + '\\n').encode())\n"
    "atexit.register(tell)\n"
    "sys.argv = ['cozone', '--worker']\n"
    "runpy.run_module('cozone', run_name='__main__', alter_sys=True)\n")


@pytest.mark.parametrize("frozen_like", [False, True], ids=["source", "frozen-stdio"])
def test_a_real_long_worker_stops_on_request_and_exits_cleanly(og_tmp, child_env, frozen_like):
    """(v0.26.2: built-in BT download retired.)  The real ``--worker`` refuses a magnet before the fake long engine: one
    ``unsupported`` error with the retirement message and a ``done``, exit code 0 (``_hard_exit``), no 「Fatal Python
    error」 (its control reader never touches sys.stdin) - also when sys.stdin is the BufferedReader the frozen windowed
    exe's ``_ensure_stdio`` opens on fd 0 (the spec is still read with os.read, so the refusal proves fd 0 worked)."""
    spec = TaskSpec(url=MAGNET, platform="bt", kind="single", out_dir=str(og_tmp / "dl" / "bt"))
    _retire_bt_in_child_appdata(og_tmp / "appdata")
    env = child_env(og_tmp / "appdata", **{WK.FAKE_LONG_ENV: json.dumps({"finish": False, "every": 0.05})})
    cmd = [sys.executable, "-X", "utf8"] + (["-c", _FROZEN_LIKE] if frozen_like else ["-m", "cozone", "--worker"])
    p = subprocess.Popen(cmd, cwd=str(ROOT), env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT)
    lines: list = []

    def read() -> None:
        for raw in p.stdout:
            lines.append(raw.decode("utf-8", "replace"))

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    try:
        p.stdin.write(spec.to_json().encode("utf-8") + b"\n")
        p.stdin.flush()
        rc = p.wait(timeout=60)                                   # (refused at once: the worker leaves by itself)
    finally:
        if p.poll() is None:
            p.kill()
        reader.join(10)
        p.stdin.close()
    out = "".join(lines)
    evs = [parse_line(ln) for ln in lines if ln.strip()]
    assert rc == 0 and "Fatal Python error" not in out, out[-3000:]
    err = [e for e in evs if e.get("t") == "error"]
    assert len(err) == 1 and err[0]["kind"] == "unsupported" and err[0]["msg"] == BT_REMOVED_MESSAGE, out[-3000:]
    assert not err[0]["need_login"] and not err[0]["need_verify"], out[-3000:]
    done = [e for e in evs if e.get("t") == "done"]
    assert done == [{"t": "done", "ok": 0, "skip": 0, "fail": 0, "incomplete": False}], out[-3000:]
    assert not (og_tmp / "dl").exists(), "the refused worker creates no download directory"
    if frozen_like:
        assert any(e.get("msg") == "STDIN BufferedReader" for e in evs), "(fd 0 was sys.stdin, never read through)"


# ====================================================================== C3 the real Emitter -> the real Scheduler._run
class PipeWorker:
    """``spawn_worker`` without a process: the real ``run_worker`` (the fake long engine) in a thread of this process,
    behind real pipes - the scheduler writes the spec and its control lines on ``stdin`` and reads the Emitter's events
    from ``stdout``; the worker's side reads with ``read_spec`` / ``start_control`` (os.read), as ``--worker`` does."""

    def __init__(self):
        r_in, w_in = os.pipe()
        r_out, w_out = os.pipe()
        self.stdin = os.fdopen(w_in, "wb", buffering=0)
        self.stdout = os.fdopen(r_out, "rb")
        self._in, self._out = r_in, os.fdopen(w_out, "w", encoding="utf-8", newline="\n")
        self.pid, self.returncode, self.killed = 0, None, 0
        self.control = None
        self.thread = threading.Thread(target=self._main, daemon=True, name="pipe-worker")
        self.thread.start()

    def _main(self) -> None:
        try:
            spec = TaskSpec.from_json(WP.read_spec(self._in))
            em = Emitter(self._out)
            self.control = WP.start_control(em, self._in)
            WK.run_worker(spec, em)
        finally:
            self.returncode = 0
            self._out.close()

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self.thread.join(timeout)
        if self.thread.is_alive():
            raise subprocess.TimeoutExpired("pipe-worker", timeout)
        return self.returncode

    def kill(self) -> None:
        """What a kill does to it here: its control channel goes (the fake engine stops at its next update)."""
        self.killed += 1
        try:
            self.stdin.close()
        except OSError:
            pass

    def close(self) -> None:
        """The end of a test: the channel goes, then the read end of the spec pipe, once nothing reads it any more
        (the control reader ends at EOF; a worker that never got its spec ends in ``read_spec``)."""
        self.kill()
        if self.control is None:
            self.thread.join(2)
        reader = self.control or self.thread
        reader.join(5)
        if not reader.is_alive():
            os.close(self._in)


def _until(pred, timeout: float) -> bool:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


def _logs(st) -> str:
    return "\n".join(m for _, _, m in list(st.logs))


@pytest.fixture
def long_sched(monkeypatch, fresh_appdata, no_dns):
    """A real Scheduler (its loop thread) whose long workers are PipeWorkers; ``_kill_tree`` is recorded."""
    monkeypatch.setattr(WK, "_find_ffmpeg", lambda spec: None)
    workers: list = []

    def spawn(job=None):
        workers.append(PipeWorker())
        return workers[-1]

    monkeypatch.setattr(S, "spawn_worker", spawn)
    killed: list = []

    def kill(proc):
        killed.append(proc)
        if isinstance(proc, PipeWorker):
            proc.kill()

    monkeypatch.setattr(S, "_kill_tree", kill)
    seen: list = []
    s = S.Scheduler(lambda: (6, {"bt": 2}), lambda st: seen.append((st.id, st.status, st.message)),
                    auto_retry=lambda: 0)
    s.workers, s.killed, s.seen = workers, killed, seen
    yield s
    s.shutdown()
    for w in workers:
        w.close()


def _fake(monkeypatch, **cfg) -> None:
    monkeypatch.setenv(WK.FAKE_LONG_ENV, json.dumps({"every": 0.05, **cfg}))


def test_real_emitter_to_real_run_transfer_pause_and_resume(long_sched, monkeypatch, og_tmp):
    # (v0.26.2: built-in BT download retired - a magnet never reaches a worker, so there is no transfer to pause/resume)
    s = long_sched
    _fake(monkeypatch, total=100 * MB, step=MB // 4, files=4, name="show", up=2048)
    root = og_tmp / "dl" / "bt"
    with pytest.raises(ER.UnsupportedError, match="未开启"):
        s.add(TaskSpec(url=MAGNET, platform="bt", kind="single", out_dir=str(root)))
    assert not s.workers and s.long_alive() == 0, "no PipeWorker is spawned for a magnet"
    old = s.restore(TS.TaskState(TaskSpec(url=MAGNET, platform="bt", kind="single", out_dir=str(root)), status=S.RUNNING))
    assert old.status == S.FAILED and old.message == BT_REMOVED_MESSAGE and old.error_reason == "bt_removed"
    assert not s.resume(old.id) and not s.restart(old.id, {"files": [0]}), "a historical row cannot go on"
    assert _until(lambda: s.long_alive() == 0 and not s.workers, 5)
    assert not root.exists() and not s.killed


def test_restart_of_a_running_queued_and_paused_long_task(long_sched, monkeypatch, og_tmp):
    # (v0.26.2: a historical BT row cannot be restarted in any state; the selection patch is refused, nothing starts)
    s = long_sched
    s.get_limits = lambda: (6, {"bt": 1})
    _fake(monkeypatch, finish=False)
    for status, url in ((S.RUNNING, MAGNET), (S.QUEUED, MAGNET2), (S.PAUSED, MAGNET3)):
        old = s.restore(TS.TaskState(TaskSpec(url=url, platform="bt", kind="single", out_dir=str(og_tmp / "bt")),
                                     status=status))
        assert old.status == S.FAILED and old.message == BT_REMOVED_MESSAGE
        before = dict(old.spec.options.bt or {})
        assert not s.restart(old.id, {"files": [1], "down_kb": 5, "junk": 1})
        assert (old.spec.options.bt or {}) == before, "the selection patch is refused with the restart"
        assert not s.resume(old.id)
    assert not s.restart("nope", {"files": [1]}) and not s.workers and s.long_alive() == 0 and not s.killed
    s.set_paused(True)                                          # (nothing of a web platform may start here)
    x = s.add(TaskSpec(url="https://x.com/nasa", platform="x", kind="profile", out_dir=str(og_tmp)))
    assert not s.restart(x.id, {"files": [1]}) and x.spec.options.bt is None, "no long task"


def test_cancel_exit_and_control_of_long_tasks(long_sched, monkeypatch, og_tmp):
    # (v0.26.2: no BT worker exists to cancel/stop; control of a historical row refuses, exit sends no stop)
    s = long_sched
    _fake(monkeypatch, finish=False)
    with pytest.raises(ER.UnsupportedError, match="未开启"):
        s.add(TaskSpec(url=MAGNET, platform="bt", kind="single", out_dir=str(og_tmp / "bt")))
    a = s.restore(TS.TaskState(TaskSpec(url=MAGNET, platform="bt", kind="single", out_dir=str(og_tmp / "bt")),
                               status=S.RUNNING))
    assert a.status == S.FAILED and a.message == BT_REMOVED_MESSAGE
    assert not s.control(a.id, "cancel") and not s.control(a.id, "pause")
    assert not s.control(a.id, "exit") and not s.control(a.id, "restart") and not s.control(a.id, "bogus")
    assert not s.control("nope", "pause")
    assert s.stop_long("exit") == 0 and s.exiting and s.long_alive() == 0
    assert s.stop_long("exit") == 0, "a stop under way is not sent again"
    assert not s.workers and not s.killed
    snap = {t["spec"]["id"]: t for t in s.snapshot()}
    assert snap[a.id]["status"] == S.FAILED


def test_stop_long_pause_and_cancel(long_sched, monkeypatch, og_tmp):
    # (v0.26.2: retired BT rows never run, so stop_long sends nothing and pause of a historical row refuses)
    s = long_sched
    _fake(monkeypatch, finish=False)
    a = s.restore(TS.TaskState(TaskSpec(url=MAGNET, platform="bt", kind="single", out_dir=str(og_tmp / "bt")),
                               status=S.RUNNING))
    b = s.restore(TS.TaskState(TaskSpec(url=MAGNET2, platform="bt", kind="single", out_dir=str(og_tmp / "bt")),
                               status=S.RUNNING))
    assert a.status == b.status == S.FAILED and a.message == BT_REMOVED_MESSAGE
    assert not s.pause(a.id) and s.stop_long("pause") == 0
    assert s.stop_long("cancel") == 0 and s.stop_long("bogus") == 0 and not s.exiting and not s.killed
    assert not s.workers and s.long_alive() == 0


def test_a_long_worker_that_ignores_the_stop_is_killed_after_the_grace(monkeypatch, fresh_appdata, og_tmp, no_dns):
    """(v0.26.2: built-in BT download retired.)  A magnet never starts a worker to ignore a stop: the scheduler retires
    the historical row before any spawn, so there is no process to kill after the grace."""
    monkeypatch.setattr(S, "BT_STOP_GRACE", 1.0)
    _fake(monkeypatch, finish=False, ignore_stop=True, every=0.1)
    procs: list = []
    real = S.spawn_worker

    def spawn(job=None):
        procs.append(real(job))
        return procs[-1]

    monkeypatch.setattr(S, "spawn_worker", spawn)
    s = S.Scheduler(lambda: (6, {"bt": 2}), lambda st: None, auto_retry=lambda: 0)
    try:
        with pytest.raises(ER.UnsupportedError, match="未开启"):
            s.add(TaskSpec(url=MAGNET, platform="bt", kind="single", out_dir=str(og_tmp / "bt")))
        st = s.restore(TS.TaskState(TaskSpec(url=MAGNET, platform="bt", kind="single", out_dir=str(og_tmp / "bt")),
                                    status=S.RUNNING))
        assert _until(lambda: st.status == S.FAILED, 10)
        assert st.message == BT_REMOVED_MESSAGE and not s.pause(st.id)
        assert procs == [] and s.long_alive() == 0 and not (og_tmp / "bt").exists()
    finally:
        s.shutdown()


def test_the_watchdog_keeps_a_heartbeating_bt_task_and_kills_a_silent_one(monkeypatch, fresh_appdata, og_tmp, no_dns):
    """(v0.26.2: built-in BT download retired.)  No BT worker runs, so the watchdog has no torrent to keep or kill; a
    historical row is retired by the scheduler itself and never counts as a platform failure or starts an update."""
    monkeypatch.setattr(S, "WATCHDOG_SECS", 5.0)
    monkeypatch.setattr(S, "WATCHDOG_EVERY", 0.2)
    _fake(monkeypatch, every=0.2, total=12 * MB, step=MB // 4)
    s = S.Scheduler(lambda: (6, {"bt": 2}), lambda st: None, auto_retry=lambda: 0)
    s.check_updates = lambda: True
    s.apply_updates = lambda: pytest.fail("a retired BT row started the extractor update")
    try:
        live = s.restore(TS.TaskState(TaskSpec(url=MAGNET, platform="bt", kind="single", out_dir=str(og_tmp / "a")),
                                      status=S.RUNNING))
        dead = s.restore(TS.TaskState(TaskSpec(url=MAGNET2, platform="bt", kind="single", out_dir=str(og_tmp / "b")),
                                      status=S.RUNNING))
        assert _until(lambda: live.status == dead.status == S.FAILED, 10)
        assert live.message == dead.message == BT_REMOVED_MESSAGE
        assert s.long_alive() == 0 and "bt" not in s._failures and not s._updating
        assert _until(lambda: s._watchdog() == [], 5)
        assert not (og_tmp / "a").exists() and not (og_tmp / "b").exists()
    finally:
        s.shutdown()


# ====================================================================== C3 slots and outcomes
def test_six_web_tasks_and_two_bt_run_at_once(bare, monkeypatch, og_tmp):
    started: list = []
    monkeypatch.setattr(S.Scheduler, "_run", lambda self, st: started.append(st.id))
    bare.get_limits = lambda: (6, {"bilibili": 10, "weibo": 10, "bt": 2})
    out = str(og_tmp)
    web = [bare.add(TaskSpec(url=f"https://space.bilibili.com/{i}", platform="bilibili", kind="profile",
                             out_dir=out)) for i in range(8)]
    # (v0.26.2: historical BT rows are retired and hold no slot - only the six web tasks run)
    bts = [bare.restore(TS.TaskState(TaskSpec(url=u, platform="bt", kind="single", out_dir=out), status=S.QUEUED))
           for u in (MAGNET, MAGNET2, MAGNET3)]
    cooled = bare.add(TaskSpec(url="https://weibo.com/u/1", platform="weibo", kind="profile", out_dir=out))
    bare.cooldown_until["weibo"] = time.time() + 600
    bare._tick()
    assert [t.status for t in web] == [S.RUNNING] * 6 + [S.QUEUED] * 2
    assert [t.status for t in bts] == [S.FAILED] * 3, "retired BT rows hold no slot"
    assert all(t.message == BT_REMOVED_MESSAGE for t in bts)
    assert cooled.status == S.QUEUED and cooled.message == "", "past the web cap: not looked at, as in v0.13"
    assert bare.running_count() == 6
    web[0].status = S.DONE
    bare._tick()
    assert [t.status for t in web[6:]] == [S.RUNNING, S.QUEUED]
    assert cooled.message == "", "(still past the cap)"
    for t in web[:7]:
        t.status = S.DONE
    bare._tick()
    assert web[7].status == S.RUNNING and cooled.message.startswith("平台限流"), "below the cap it is looked at"


def test_torrents_queued_first_take_no_web_slot(bare, monkeypatch, og_tmp):
    started: list = []
    monkeypatch.setattr(S.Scheduler, "_run", lambda self, st: started.append(st.id))
    bare.get_limits = lambda: (6, {"bilibili": 10, "bt": 2})
    # (v0.26.2: historical BT rows are retired and hold no web slot - all six web slots go to web tasks)
    bts = [bare.restore(TS.TaskState(TaskSpec(url=u, platform="bt", kind="single", out_dir=str(og_tmp)),
                                     status=S.QUEUED)) for u in (MAGNET, MAGNET2)]
    web = [bare.add(TaskSpec(url=f"https://space.bilibili.com/{i}", platform="bilibili", kind="profile",
                             out_dir=str(og_tmp))) for i in range(7)]
    bare._tick()
    assert [t.status for t in bts] == [S.FAILED] * 2 and all(t.message == BT_REMOVED_MESSAGE for t in bts)
    assert [t.status for t in web] == [S.RUNNING] * 6 + [S.QUEUED], "retired torrents hold no web slot"
    assert _until(lambda: len(started) == 6, 10)


def test_a_restarted_long_task_starts_before_the_queue(bare, monkeypatch, og_tmp):
    started: list = []
    monkeypatch.setattr(S.Scheduler, "_run", lambda self, st: started.append(st.id))
    # (v0.26.2: restart() is long-only and a historical BT row is retired; the restart-front ordering is kept on a web
    #  task whose stop was requested with why='restart' - _finish requeues it ahead of the queue)
    bare.get_limits = lambda: (1, {"bilibili": 1})
    early = bare.add(TaskSpec(url="https://space.bilibili.com/1", platform="bilibili", kind="profile",
                              out_dir=str(og_tmp)))
    assert bare.pause(early.id) and early.status == S.PAUSED
    a = bare.add(TaskSpec(url="https://space.bilibili.com/2", platform="bilibili", kind="profile",
                          out_dir=str(og_tmp)))
    bare._tick()
    assert a.status == S.RUNNING and _until(lambda: started == [a.id], 10)
    assert bare.resume(early.id) and early.status == S.QUEUED and early.order < a.order
    a.proc = a.ctl_proc = _ScriptProc()
    a.stopping = "restart"                          # (its stop was requested to start again with a new selection)
    bare._finish(a, [], False)                       # (the worker saved its resume point and left: done stopped)
    assert a.status == S.QUEUED and a.message == S.RESTART_NOTE and a.order < early.order
    bare._tick()
    assert a.status == S.RUNNING and early.status == S.QUEUED, "the restarted task goes first"
    assert _until(lambda: started == [a.id, a.id], 10)
    old = _long_task(bare, url=MAGNET, out=og_tmp)
    assert not bare.restart(old.id, {"files": [0]}), "a historical BT row cannot be restarted"
    web = bare.add(TaskSpec(url="https://space.bilibili.com/3", platform="bilibili", kind="profile",
                            out_dir=str(og_tmp)))
    assert not bare.restart(web.id, {"files": [0]}), "restart() is long-only: a web task refuses it"


def test_a_stopping_long_task_keeps_its_note(bare, monkeypatch, og_tmp):
    """While its worker saves the resume point, the task line keeps 「暂停中…（保存续传点）」: the worker's log lines
    and file events go to the log only."""
    st = _long_task(bare, out=og_tmp)
    st.status, st.proc = S.RUNNING, _ScriptProc()
    assert bare.pause(st.id) and st.stopping == "pause" and st.message == S.STOP_NOTES["pause"]
    # while the worker saves its resume point, its log lines go to the log only - the task line keeps the stop note
    bare._log(st, "info", "正在保存续传数据")
    bare._log(st, "warn", "tracker 没有回应")
    assert st.message == S.STOP_NOTES["pause"], "the note stays while the resume point is saved"
    assert "tracker 没有回应" in _logs(st)
    bare._finish(st, [], False)                       # (the worker saved and left: done stopped under a pause)
    assert st.status == S.PAUSED


def test_the_watchdog_leaves_a_stopping_long_task_to_its_grace(bare):
    class Alive:
        pid = 0

        def poll(self):
            return None

    st = _long_task(bare)
    st.status, st.proc, st.stopping = S.RUNNING, Alive(), "exit"
    st.last_event_at = time.monotonic() - S.WATCHDOG_SECS - 5
    assert bare._watchdog() == [] and not st.stalled and not bare.killed, "BT_STOP_GRACE ends it, not the watchdog"
    st.stopping, bare._last_watch = "", 0.0
    assert bare._watchdog() == [st] and st.stalled and bare.killed == [st.proc]


def test_a_long_task_starting_at_the_exit_gets_its_stop_after_the_spec(bare, monkeypatch, og_tmp):
    """(v0.26.2: built-in BT download retired.)  At the exit no BT worker is started to receive a stop line: the
    historical row is retired before any spawn, and stop_long('exit') sends nothing (there is no long worker)."""
    st = _long_task(bare, out=og_tmp)
    st.status = S.RUNNING
    assert bare.stop_long("exit") == 0 and bare.exiting, "(no BT worker: nothing to send)"
    spawned: list = []
    monkeypatch.setattr(S, "spawn_worker", lambda job=None: spawned.append(1))
    bare._run_attempt(st)                             # (a BT task starting at the exit is refused, never spawned)
    assert st.status == S.FAILED and st.message == BT_REMOVED_MESSAGE and st.proc is None
    assert spawned == [] and not (og_tmp / "bt").exists()


def _fail(sched, st, errors, kind=ErrorKind.TRANSIENT, **kw) -> None:
    st.status = S.RUNNING
    sched._finish(st, list(errors), False, kind=kind, completed=True, **kw)


def test_bt_failures_never_cool_throttle_or_update(bare, monkeypatch):
    calls: list = []
    bare.check_updates = lambda: True
    bare.last_update_time = lambda: 0.0
    bare.apply_updates = lambda: calls.append(1) or {}
    for i in range(3):
        st = _long_task(bare, url="magnet:?xt=urn:btih:" + f"{i:x}" * 40)
        _fail(bare, st, ["HTTP 500：tracker 返回错误"])
        assert st.status == S.FAILED and S.LONG_FAIL_NOTE in _logs(st)
    rl = _long_task(bare, url=MAGNET2)
    _fail(bare, rl, ["HTTP 429: Too Many Requests"], kind=ErrorKind.RATE_LIMITED)
    lost = _long_task(bare, url=MAGNET3)
    lost.status = S.RUNNING
    bare._finish(lost, [], False, lost=True)
    assert lost.status == S.FAILED and lost.message == S.LONG_LOST and lost.error_kind == "transient"
    time.sleep(0.3)
    assert calls == [] and "bt" not in bare._failures and bare.cooldown_until == {} and bare.throttle == {}
    assert not bare._updating
    # the same three failures of a web platform do start the update (the rule is the platform's, not the text's)
    for i in range(3):
        st = bare.add(TaskSpec(url=f"https://space.bilibili.com/{i}", platform="bilibili", kind="profile",
                               out_dir="."))
        _fail(bare, st, ["HTTP 500：tracker 返回错误"])
    assert _until(lambda: calls == [1], 10)


def test_long_tasks_disk_strikes_count_payload_as_written(bare, monkeypatch):
    monkeypatch.setattr(S, "free_space", lambda path: (500 * GIB, 1000 * GIB))
    full = ["[Errno 28] No space left on device"]
    # (v0.26.2: the disk-strike contract is kept on a web task - payload as written resets the strikes)
    st = bare.add(TaskSpec(url="https://space.bilibili.com/1", platform="bilibili", kind="profile", out_dir="."))
    for _ in range(S.DISK_STRIKES + 1):
        st.status = S.RUNNING
        st.ok = 1                                   # (this attempt saved a file before the disk filled up)
        bare._finish(st, full, False, kind=ErrorKind.LOCAL, completed=True, local="disk")
        assert st.status == S.QUEUED and st.local_wait == "disk" and st.disk_strikes == 0
    st2 = bare.add(TaskSpec(url="https://space.bilibili.com/2", platform="bilibili", kind="profile", out_dir="."))
    for n in range(1, S.DISK_STRIKES + 1):
        st2.status = S.RUNNING
        bare._finish(st2, full, False, kind=ErrorKind.LOCAL, completed=True, local="disk")
        if n < S.DISK_STRIKES:
            assert st2.status == S.QUEUED and st2.disk_strikes == n
    assert st2.status == S.FAILED and st2.message == S.DISK_FAILED.format(n=S.DISK_STRIKES), "no payload: strikes"
    bt = _long_task(bare)                           # (a historical BT row is retired by the requeue, never waits)
    bt.status, bt.ok = S.RUNNING, 1
    bare._finish(bt, full, False, kind=ErrorKind.LOCAL, completed=True, local="disk")
    assert bt.status == S.FAILED, "a historical BT row is retired, never requeued to wait at the disk gate"


def test_a_completed_long_task_reports_its_transfer(bare):
    st = _long_task(bare)
    st.status = S.RUNNING
    bare._track_transfer(st, {"name": "show", "folder": "D:\\dl\\bt\\show", "state": "finished",
                              "done": int(23.4 * GIB), "total": int(23.4 * GIB), "got": GIB, "down": 0, "up": 0,
                              "uploaded": 180 * MB, "peers": 0, "seeds": 0, "eta": 0, "files": 12, "hint": ""})
    bare._finish(st, [], False, completed=True)
    assert st.status == S.DONE and st.message == "完成：12 个文件，23.4 GB（上传 180 MB）"
    empty = _long_task(bare, url=MAGNET2)
    empty.status = S.RUNNING
    bare._finish(empty, [], False, completed=True)
    assert empty.status == S.FAILED and empty.message == "没有找到可下载的内容", "nothing reported, nothing found"
    files = _long_task(bare, url=MAGNET3)
    files.status, files.ok = S.RUNNING, 3
    bare._finish(files, [], False, completed=True)
    assert files.status == S.DONE and files.message == "完成：新下载 3，已存在 0", "(no transfer: the usual text)"


def test_a_lost_long_worker_waits_on_an_almost_full_drive(bare, monkeypatch):
    bare.get_reserve_gb = lambda: 2.0
    room = {"free": int(2.5 * GIB)}
    monkeypatch.setattr(S, "free_space", lambda path: (room["free"], 1000 * GIB))
    full = ["[Errno 28] No space left on device"]
    # (v0.26.2: the disk-wait contract is kept on a web task; a historical BT row is retired, never waited on)
    st = bare.add(TaskSpec(url="https://space.bilibili.com/1", platform="bilibili", kind="profile", out_dir="."))
    st.status, st.ok = S.RUNNING, 1                 # (payload this attempt, then the disk is almost full)
    bare._finish(st, full, False, kind=ErrorKind.LOCAL, completed=True, local="disk")
    assert st.status == S.QUEUED and st.local_wait == "disk" and st.error_kind == "local"
    assert st.message.startswith(S.DISK_WAIT_PREFIX) and st.retries == 0 and st.disk_strikes == 0
    room["free"] = 400 * GIB
    bare.go_on_disk()
    assert _until(lambda: st.local_wait == "", 5), "plenty of room releases the disk wait"
    bt = _long_task(bare)                           # (a lost BT worker on a full drive is retired, not waited on)
    bt.status, bt.xfer_got = S.RUNNING, 5
    bare._finish(bt, [], False, lost=True)
    assert bt.status == S.FAILED, "a lost historical BT worker is retired, never requeued to wait"
    bt2 = _long_task(bare, url=MAGNET2)             # (plenty of room: still retired, no platform failure)
    bt2.status, bt2.xfer_got = S.RUNNING, 5
    bare._finish(bt2, [], False, lost=True)
    assert bt2.status == S.FAILED and "bt" not in bare._failures


@pytest.mark.parametrize("platform,url", [("youtube", "https://www.youtube.com/@nasa"), ("bt", MAGNET)])
def test_youtube_and_bt_never_end_as_need_login(bare, monkeypatch, platform, url):
    from cozone.engines import base as eng_base

    if platform == "bt":
        # (v0.26.2: built-in BT download retired - a magnet is refused at admission and a historical row is retired,
        #  never a login problem; a BT error is never classified as need_login)
        with pytest.raises(ER.UnsupportedError, match="未开启"):
            bare.add(TaskSpec(url=url, platform="bt", kind="single", out_dir="."))
        old = bare.restore(TS.TaskState(TaskSpec(url=url, platform="bt", kind="single", out_dir="."),
                                        status=S.RUNNING))
        assert old.status == S.FAILED and old.message == BT_REMOVED_MESSAGE and old.error_reason == "bt_removed"
        assert not old.login_problem and not bare._holding and not bare.held_platforms()
        for exc in (ER.NeedLoginError("需要登录才能观看"), eng_base.NeedLogin("login required")):
            ev = WK.error_event_for(exc, "bt")
            assert ev["kind"] != "need_login" and not ev["need_login"] and not ev["need_verify"], (exc, ev)
        return

    for exc in (ER.NeedLoginError("需要登录才能观看"), ER.NeedVerifyError(), eng_base.NeedLogin("login required"),
                RuntimeError("Sign in to confirm you're not a bot: log in")):
        ev = WK.error_event_for(exc, platform)
        assert ev["kind"] == "permanent" and not ev["need_login"] and not ev["need_verify"], (exc, ev)
        assert WK.error_event_for(exc, "x")["kind"] in ("need_login", "need_verify"), "(the platforms with a login)"
        assert WK.error_event_for(exc)["kind"] in ("need_login", "need_verify"), "(no platform: as before)"
    for ev in ({"t": "error", "msg": "需要登录", "kind": "need_login", "need_login": True, "need_verify": False},
               {"t": "error", "msg": "验证", "kind": "need_verify", "need_login": False, "need_verify": True},
               {"t": "error", "msg": "This video requires you to log in", "need_login": False}):
        st = bare.add(TaskSpec(url=url, platform=platform, kind="single", out_dir="."))
        st.status = S.RUNNING
        _script(monkeypatch, [ev, {"t": "done", "ok": 0, "skip": 0, "fail": 0, "incomplete": False}])
        bare._run(st)
        assert st.status == S.FAILED and st.error_kind == "permanent" and st.retries == 0, (ev, st.status)
        assert not st.login_problem and not bare._holding and not bare.held_platforms()
    st = bare.add(TaskSpec(url=url, platform=platform, kind="single", out_dir="."))
    st.status = S.RUNNING
    bare._finish(st, ["login required"], True)                       # (the keyword fallback, a need_login flag)
    assert st.status == S.FAILED and st.error_kind == "permanent"
    x = bare.add(TaskSpec(url="https://x.com/nasa", platform="x", kind="profile", out_dir="."))
    x.status = S.RUNNING
    bare._finish(x, ["login required"], True)
    assert x.status == S.NEED_LOGIN, "a platform with a login keeps NEED_LOGIN"


def test_a_long_tasks_engine_error_through_the_worker(monkeypatch, og_tmp):
    """(v0.26.2: built-in BT download retired.)  In-process ``run_worker`` refuses a magnet before the fake engine or any
    session: one ``unsupported`` error with the retirement message and a ``done``, no download directory - a stop request
    cannot revive the retired engine."""
    monkeypatch.setattr(WK, "_find_ffmpeg", lambda spec: None)
    spec = TaskSpec(url=MAGNET, platform="bt", kind="single", out_dir=str(og_tmp))
    _fake(monkeypatch, error={"kind": "need_login", "msg": "tracker 要求登录"})
    buf = io.StringIO()
    WK.run_worker(spec, Emitter(buf))
    (err,) = [e for e in _events(buf) if e["t"] == "error"]
    assert (err["kind"], err["need_login"], err["msg"]) == ("unsupported", False, BT_REMOVED_MESSAGE)
    assert _events(buf)[-1]["t"] == "done" and not (og_tmp / "bt").exists()
    _fake(monkeypatch, finish=False)
    buf = io.StringIO()
    em = Emitter(buf)
    em.control.put({"op": "stop", "why": "cancel"})
    WK.run_worker(TaskSpec(url=MAGNET, platform="bt", kind="single", out_dir=str(og_tmp), id="t2"), em)
    evs = _events(buf)
    (err2,) = [e for e in evs if e["t"] == "error"]
    assert err2["kind"] == "unsupported" and err2["msg"] == BT_REMOVED_MESSAGE and evs[-1]["t"] == "done"
