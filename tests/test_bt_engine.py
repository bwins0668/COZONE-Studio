"""v0.14 G2: the BT engine (engines/bt_engine.py) in this process (``run_worker`` in a thread, tests/bt_local.py)
against seeding sessions on 127.0.0.1: .torrent and magnet tasks (v1 / v2 / hybrid, metadata over ut_metadata only),
file choices and a restart with another choice, bad pieces, stop and resume (at most one piece fetched again, no full
check), finished torrents run again, the timeouts, dry runs, the upload cap and its end at completion, keep-awake,
the synced-folder warning, the selftest.  After every test no alert of any session named an address but 127.0.0.1."""
from __future__ import annotations

import time
from pathlib import Path

import pytest

import bt_local as BL
import native_deps
from cozone.core import torrent_meta as TM
from cozone.core.errors import ErrorKind
from cozone.engines import bt_engine as BE
from cozone.engines import bt_safety, bt_session

pytestmark = [native_deps.requires_libtorrent, pytest.mark.bt_open]
MB = BL.MB
REAL_KEEP_AWAKE = BE.keep_awake


@pytest.fixture(autouse=True)
def bt_env(fresh_appdata, monkeypatch):
    """A fresh %APPDATA%, keep-awake recorded (not asked of Windows), the process-wide dry-run switch off again
    afterwards (``run_worker`` sets it for the one task of a worker process), and the loopback audit afterwards."""
    from cozone.engines import base

    calls: list = []
    monkeypatch.setattr(BE, "keep_awake", lambda on: calls.append(on) or True)
    monkeypatch.setattr(base, "DRY_RUN", False)
    first = len(bt_session.opened)
    yield calls
    for s in bt_session.opened[first:]:
        BL.assert_loopback(s)


def _files(ev) -> list:
    return [(e["status"], e["path"]) for e in ev.of("file")]


def _same(root: Path, src: Path, ev) -> None:
    for _status, p in _files(ev):
        rel = Path(p).relative_to(root)
        assert BL.digest(Path(p)) == BL.digest(src / rel), rel


def _got(ev) -> int:
    return max([int(e.get("got") or 0) for e in ev.of("transfer")] or [0])


@pytest.mark.parametrize("enabled", [(True, True, True), (False, False, False), (True, False, True)])
def test_resume_discovery_flags_follow_current_options(og_tmp, monkeypatch, enabled):
    """Real fastresume encoding preserves disable flags; current settings must replace them."""
    from types import SimpleNamespace

    import libtorrent as lt

    from cozone.core.events import Emitter
    from cozone.engines import bt_storage

    keys = ("dht", "pex", "lsd")
    options = dict(zip(keys, enabled, strict=True))
    magnet = "magnet:?xt=urn:btih:" + "ab" * 20
    run = BE._Run(BL.bt_spec(magnet, og_tmp / "bt", **options), Emitter(BL.Events()))
    atp = lt.parse_magnet_uri(magnet)
    atp.save_path = run.incomplete
    disabled = (lt.torrent_flags.disable_dht, lt.torrent_flags.disable_pex, lt.torrent_flags.disable_lsd)
    preserved = int(lt.torrent_flags.apply_ip_filter)
    atp.flags = int(atp.flags) | preserved
    for flag in disabled:
        atp.flags = int(atp.flags) | int(flag)
    resume = bytes(lt.write_resume_data_buf(atp))
    restored = lt.read_resume_data(resume)
    assert all(int(restored.flags) & int(flag) for flag in disabled), "native resume must carry the old flags"
    captured = []
    monkeypatch.setattr(bt_storage, "load_resume", lambda ident: resume)
    run.session = SimpleNamespace(lt=lt, peer_log=lambda on: None,
                                  add_torrent=lambda params: captured.append(params) or SimpleNamespace())
    run.add(b"")
    (added,) = captured
    for key, flag in zip(keys, disabled, strict=True):
        assert bool(int(added.flags) & int(flag)) is not options[key], key
    assert int(added.flags) & preserved
    assert not int(added.flags) & (int(lt.torrent_flags.paused) | int(lt.torrent_flags.auto_managed)
                                   | int(lt.torrent_flags.upload_mode) | int(lt.torrent_flags.seed_mode))


def test_metadata_discovery_diagnostics_are_observed_private_and_rate_limited(og_tmp):
    """Tracker passkeys/native messages never enter logs; native unknown stays unknown."""
    from types import SimpleNamespace

    import libtorrent as lt

    from cozone.core.events import Emitter

    def unsafe_message():
        raise AssertionError("native diagnostic messages can contain secrets")

    probes = []

    def observed_status():
        probes.append(True)
        return SimpleNamespace(dht_nodes=0)

    native = SimpleNamespace(
        status=observed_status, is_dht_running=lambda: True,
        is_listening=lambda: True, is_paused=lambda: False, listen_port=lambda: 54321,
        get_settings=lambda: {"dht_bootstrap_nodes": "router.fixture.invalid:6881"},
    )
    session = bt_session.BtSession(lt, native, bt_session.options(), loopback=True, env={})
    tracker_error = type("tracker_error_alert", (), {})()
    tracker_error.error = SimpleNamespace(value=lambda: 7)
    tracker_error.status_code = 403
    tracker_error.url = "http://127.0.0.1:1234/secret-passkey/announce?token=secret-token"
    tracker_error.message = unsafe_message
    extra = []
    for kind in ("listen_failed_alert", "tracker_warning_alert", "udp_error_alert"):
        alert = type(kind, (), {})()
        alert.error, alert.message = SimpleNamespace(value=lambda: 8), unsafe_message
        extra.append(alert)
    native.pop_alerts = lambda: [tracker_error, *extra]
    session.alerts()
    events = BL.Events()
    run = BE._Run(BL.bt_spec("magnet:?xt=urn:btih:" + "ab" * 20, og_tmp / "bt", dht=True), Emitter(events))
    run.session, run.handle = session, SimpleNamespace(trackers=lambda: [])
    status = SimpleNamespace(num_peers=0)
    run._metadata_diagnostic(status, now=100, elapsed=0)
    run._metadata_diagnostic(status, now=101, elapsed=1)
    run._metadata_diagnostic(status, now=110, elapsed=10)
    for now in (110.1, 110.5, 111):
        run._metadata_diagnostic(status, now=now, elapsed=now - 100)
    assert len(probes) == 2, "stable diagnostics must also bound native sampling"
    run._metadata_diagnostic(status, now=130, elapsed=30)
    session.alerts()
    run._metadata_diagnostic(status, now=131, elapsed=31)
    run._metadata_diagnostic(status, now=140, elapsed=40)
    assert len(events.of("log")) == 3
    text = events.logs()
    assert "DHT节点0" in text and "引导配置1" in text and "端口54321" in text
    assert "tracker错误1次/错误码7/HTTP 403" in text and "tracker错误2次" in text
    assert all(category in text for category in ("监听失败1次/错误码8", "tracker警告1次", "UDP错误1次/错误码8"))
    assert "可能仍在引导或UDP受限" in text
    assert all(secret not in text for secret in ("secret-passkey", "secret-token", "http://", "router.fixture"))
    assert session.addresses == {"127.0.0.1"}

    def unavailable():
        raise RuntimeError("unavailable")

    native.status = unavailable
    observed = session.discovery_status()
    assert observed["dht_nodes"] is None
    run._metadata_diagnostic(status, now=150, elapsed=50)
    assert "DHT节点未知" in events.of("log")[-1]["msg"]
    assert "尚未加入DHT网络" not in events.of("log")[-1]["msg"]
    tracker_error.status_code = 0
    session.alerts()
    run._metadata_diagnostic(status, now=160, elapsed=60)
    assert "tracker错误3次/错误码7" in events.of("log")[-1]["msg"]
    assert "HTTP 403" not in events.of("log")[-1]["msg"], "a previous HTTP failure is not the current error"


def test_metadata_without_initial_discovery_source_explains_next_step(og_tmp):
    from types import SimpleNamespace

    import libtorrent as lt

    from cozone.core.events import Emitter

    events = BL.Events()
    run = BE._Run(BL.bt_spec("magnet:?xt=urn:btih:" + "ab" * 20, og_tmp / "bt"), Emitter(events))
    run.session = bt_session.BtSession(lt, None, run.opts, loopback=True, env={})
    run.handle = SimpleNamespace(trackers=lambda: [])
    run._metadata_diagnostic(SimpleNamespace(num_peers=0), now=1, elapsed=0)
    assert "缺少互联网初始节点来源" in events.logs() and "启用DHT" in events.logs()
    assert "DHT节点未知" in events.logs() and "监听未知" in events.logs()


@pytest.fixture
def show(og_tmp):
    src = BL.payload(og_tmp / "src", {"show/a.mkv": 3 * MB + 5, "show/sub/b.mkv": 2 * MB + 9, "show/c.exe": 70_000})
    return src


@pytest.mark.parametrize("version", ["v1", "v2", "hybrid"])
def test_a_magnet_fetches_its_metadata_from_the_peers_and_keeps_it(og_tmp, show, version, bt_env):
    data = BL.make_torrent(show, "show", version)
    info = TM.read_torrent(data)
    seeder = BL.Seeder(data, show, up_kb=3 * 1024)
    try:
        root = og_tmp / "dl" / "bt"
        ev, em = BL.run_engine(BL.bt_spec(BL.magnet_of(data), root, peers=[seeder.peer]))
    finally:
        seeder.close()
    assert not ev.of("error") and ev.of("done")[-1] == {"t": "done", "ok": 3, "skip": 0, "fail": 0,
                                                        "incomplete": False}
    _same(root, show, ev)
    states = [e["state"] for e in ev.of("transfer")]
    assert states[0] == "metadata" and states[-2:] == ["moving", "finished"] and "downloading" in states
    stored = TM.read_torrent(TM.torrent_path(info.ident))
    assert stored.ident == info.ident and [f.path for f in stored.files] == [f.path for f in info.files]
    st = TM.load_state(info.ident)
    assert st["root"] == str(root) and st["incomplete"] == TM.incomplete_dir(root, info.ident)
    assert st["final"] == "show" and st["done"] == st["total"] == info.total
    assert not (root / TM.INCOMPLETE_DIR).exists(), "the .incomplete folder went once it was empty"
    assert not TM.resume_path(info.ident).exists(), "a finished torrent keeps no resume data"
    assert bt_safety.read_zone(root / "show" / "c.exe") == 3 and bt_safety.read_zone(root / "show" / "a.mkv") is None
    assert bt_env == [], "keep_awake is off in QUIET"


def test_a_torrent_file_task_and_its_events(og_tmp, show, bt_env):
    data = BL.make_torrent(show, "show", "v1")
    info = TM.read_torrent(data)
    magnet = TM.store_torrent(data)                                    # (what a drop does)
    seeder = BL.Seeder(data, show, up_kb=4 * 1024)
    try:
        root = og_tmp / "dl" / "bt"
        spec = BL.bt_spec(magnet, root, peers=[seeder.peer], torrent=str(TM.torrent_path(info.ident)),
                          keep_awake=True)
        ev, em = BL.run_engine(spec)
    finally:
        seeder.close()
    assert not ev.of("error") and len(_files(ev)) == 3
    _same(root, show, ev)
    timed = [(t, e) for t, e in ev.timed() if e.get("t") in ("transfer", "file", "done")]
    kinds = [e["t"] if e["t"] != "transfer" else e["state"] for _, e in timed]
    assert kinds[0] in ("checking", "downloading") and "metadata" not in kinds, ".torrent: no metadata phase"
    moving, finished = kinds.index("moving"), len(kinds) - 2
    assert kinds[finished] == "finished" and kinds[-1] == "done"
    assert all(k == "file" for k in kinds[moving + 1:finished]), "file events only after the move"
    xf = [(t, e) for t, e in timed if e["t"] == "transfer"]
    for (t0, a), (t1, b) in zip(xf, xf[1:], strict=False):
        assert t1 - t0 >= 0.9 or a["state"] != b["state"], "at most one transfer event a second"
    last = xf[-1][1]
    assert (last["folder"], last["done"], last["total"], last["files"]) == (str(root / "show"), info.total,
                                                                          info.total, 3)
    assert xf[0][1]["folder"] == TM.incomplete_dir(root, info.ident) and xf[0][1]["name"] == "show"
    assert bt_env == [True, False], "keep-awake on while it ran, released at the end"


@pytest.mark.parametrize("version", ["v1", "v2"])
def test_a_file_choice_then_a_restart_with_more_files(og_tmp, show, version):
    """(v2: a btmh magnet gets no early priorities - the choice is applied the moment its metadata arrives.)"""
    data = BL.make_torrent(show, "show", version)
    info = TM.read_torrent(data)
    names = [f.path[-1] for f in info.files]
    a, b = names.index("a.mkv"), names.index("b.mkv")
    magnet = BL.magnet_of(data)
    seeder = BL.Seeder(data, show)
    try:
        root = og_tmp / "dl" / "bt"
        ev, _ = BL.run_engine(BL.bt_spec(magnet, root, peers=[seeder.peer], files=[b]))
        assert [Path(p).name for _, p in _files(ev)] == ["b.mkv"] and not ev.of("error")
        assert sorted(p.name for p in (root / "show").rglob("*") if p.is_file()) == ["b.mkv"]
        first = _got(ev)
        assert first < info.files[b].size + 1 * MB, f"{first} bytes: the other files were not fetched"
        ev2, _ = BL.run_engine(BL.bt_spec(magnet, root, peers=[seeder.peer], files=[a, b]))
    finally:
        seeder.close()
    assert not ev2.of("error")
    assert sorted((s, Path(p).name) for s, p in _files(ev2)) == [("ok", "a.mkv"), ("skip", "b.mkv")]
    assert _got(ev2) < info.files[a].size + 2 * info.piece_length, "b was not fetched again"
    assert first >= info.files[b].size
    assert ev2.of("transfer")[-1]["files"] == 2 and ev2.of("transfer")[-1]["total"] == \
        info.files[a].size + info.files[b].size
    _same(root, show, ev2)


def test_bad_pieces_are_fetched_again_from_a_good_peer(og_tmp, show):
    data = BL.make_torrent(show, "show", "v1", piece=64 * 1024)
    bad = BL.Seeder(data, show, corrupt=[10, 70_000, 3 * MB], extra={"disable_hash_checks": True},
                    work=og_tmp / "bad")
    good = BL.Seeder(data, show, up_kb=2 * 1024)
    try:
        root = og_tmp / "dl" / "bt"
        ev, _ = BL.run_engine(BL.bt_spec(BL.magnet_of(data), root, peers=[bad.peer, good.peer],
                                         encryption="disabled"))
    finally:
        bad.close()
        good.close()
    assert not ev.of("error") and len(_files(ev)) == 3
    _same(root, show, ev)
    assert "校验失败，重新下载" in ev.logs(), "the bad seeder's pieces failed and came again"


@pytest.mark.parametrize("version", ["v1", "v2"])
def test_stop_then_resume_fetches_at_most_one_piece_again(og_tmp, monkeypatch, version):
    """(v2: a btmh magnet - its kept metadata has no piece layers, the hashes come back from the resume data.)"""
    src = BL.payload(og_tmp / "src", {"big/a.bin": 20 * MB, "big/b.bin": 12 * MB})
    data = BL.make_torrent(src, "big", version, piece=1 * MB)
    info = TM.read_torrent(data)
    seeder = BL.Seeder(data, src, up_kb=6 * 1024)
    root = og_tmp / "dl" / "bt"
    spec = BL.bt_spec(BL.magnet_of(data), root, peers=[seeder.peer])
    have: list = []                                 # the pieces each attempt hands libtorrent from its resume data
    real_add = bt_session.BtSession.add_torrent

    def add(self, atp):
        if self is not seeder.session:
            have.append(sum(1 for x in atp.have_pieces if x))
        return real_add(self, atp)

    monkeypatch.setattr(bt_session.BtSession, "add_torrent", add)
    try:
        asked: dict = {}

        def stop_at(ev):
            if BL.downloaded(ev) >= 12 * MB:
                asked.setdefault("at", time.monotonic())
                return True
            return False

        ev, _ = BL.run_engine(spec, stop_when=stop_at)
        done_t = [t for t, e in ev.timed() if e.get("t") == "done"][0]
        assert ev.of("done")[-1].get("stopped") is True and not ev.of("error") and not ev.of("file")
        assert done_t - asked["at"] < 4.0, "well inside the 8 s stop grace"
        assert "已按要求停止（暂停）" in ev.logs() and TM.resume_path(info.ident).is_file()
        saved = TM.load_state(info.ident)["done"]
        assert 12 * MB <= saved < info.total
        ev2, _ = BL.run_engine(spec)
    finally:
        seeder.close()
    assert not ev2.of("error") and len(_files(ev2)) == 2
    again = _got(ev2) - (info.total - saved)
    assert again <= info.piece_length, f"{again} bytes fetched again"
    assert "对不上" not in ev2.logs(), "the resume data was taken: no full check"
    # the resume data reached libtorrent; its have list holds only the pieces checked at the stop: pieces that had
    # arrived but still waited for their hash check (several under load) come back as unfinished pieces instead,
    # which ``again`` above covers
    assert have[0] == 0 and 0 < have[-1] <= saved // info.piece_length + 1, (have, saved)
    _same(root, src, ev2)


@pytest.mark.parametrize("tail", ["%20&dn=show", ".torrent&dn=show", "&xt=urn:btih:" + "cd" * 20],
                         ids=["space-after-the-hash", "text-glued-to-the-hash", "a-second-hash"])
def test_a_magnet_libtorrent_would_refuse_or_misread_gets_its_torrent(og_tmp, show, tail):
    """Links the router takes as this torrent, that libtorrent's own parser refuses (「invalid info-hash」) or reads as
    another torrent (the last xt wins there): the engine hands libtorrent torrent_meta's reading."""
    from cozone.core.router import classify

    data = BL.make_torrent(show, "show", "v1")
    info = TM.read_torrent(data)
    url = f"magnet:?xt=urn:btih:{info.btih}{tail}"
    assert classify(url).ident == info.ident
    seeder = BL.Seeder(data, show)
    try:
        root = og_tmp / "dl" / "bt"
        ev, _ = BL.run_engine(BL.bt_spec(url, root, peers=[seeder.peer]), timeout=60)
    finally:
        seeder.close()
    assert not ev.of("error") and len(_files(ev)) == 3, ev.lines[-5:]
    _same(root, show, ev)


def test_a_changed_single_file_is_fetched_again_beside_it(og_tmp):
    """A finished single-file torrent whose file was changed (another length): 重试 fetches it again into 「 (2)」 - the
    changed file is never overwritten, nothing stays in .incomplete, and the next run finds the new one."""
    src = BL.payload(og_tmp / "src", {"one.iso": 3 * MB + 7})
    data = BL.make_torrent(src, "one.iso", "v1")
    ident = TM.read_torrent(data).ident
    magnet = TM.store_torrent(data)
    seeder = BL.Seeder(data, src)
    root = og_tmp / "dl" / "bt"
    try:
        BL.run_engine(BL.bt_spec(magnet, root, peers=[seeder.peer]))
        (root / "one.iso").write_bytes(b"the user's own edit")
        ev, _ = BL.run_engine(BL.bt_spec(magnet, root, peers=[seeder.peer]))
        n = len(bt_session.opened)
        ev3, _ = BL.run_engine(BL.bt_spec(magnet, root, peers=[seeder.peer]))
    finally:
        seeder.close()
    assert not ev.of("error") and _files(ev) == [("ok", str(root / "one (2).iso"))], _files(ev)
    assert BL.digest(root / "one (2).iso") == BL.digest(src / "one.iso")
    assert (root / "one.iso").read_bytes() == b"the user's own edit", "never overwritten"
    assert not (root / TM.INCOMPLETE_DIR).exists() and TM.load_state(ident)["final"] == "one (2).iso"
    assert _files(ev3) == [("skip", str(root / "one (2).iso"))] and len(bt_session.opened) == n


def test_torrents_that_cannot_be_saved_are_refused_before_any_session(og_tmp):
    """A torrent of nothing but a symlink and a pad file, a .torrent torrent_meta reads but libtorrent refuses (a v2
    piece size that is no power of two), a stored .torrent that is not the magnet's: one Chinese PermanentError each,
    no session."""
    only_links = BL.bad_torrent([(["link"], 0, "l"), ([".pad", "1"], 1, "p")])
    tree = {b"a.bin": {b"": {b"length": 5, b"pieces root": b"\x02" * 32}}}
    odd_piece = TM.bencode({"info": {"name": "a.bin", "piece length": 20000, "meta version": 2, "file tree": tree},
                            "piece layers": {}})
    other = "e" * 40                                # (a file in bt\torrents that is not this magnet's torrent)
    TM.torrent_path(other).write_bytes(BL.bad_torrent([(["a.bin"], 1)]))
    n = len(bt_session.opened)
    for url, want in ((TM.store_torrent(only_links), BE.NOTHING), (TM.store_torrent(odd_piece), BE.UNREADABLE),
                      ("magnet:?xt=urn:btih:" + other, BE.WRONG_TORRENT)):
        ev, _ = BL.run_engine(BL.bt_spec(url, og_tmp / "dl" / "bt"))
        err = ev.of("error")
        assert len(err) == 1 and err[0]["kind"] == ErrorKind.PERMANENT.value and err[0]["msg"] == want, ev.lines[-4:]
    assert len(bt_session.opened) == n, "no session"
    assert not (og_tmp / "dl").exists(), "nothing was made below the BT root"


def test_a_finished_torrent_runs_again_without_a_session_and_fills_a_gap(og_tmp, show):
    data = BL.make_torrent(show, "show", "v1")
    magnet = TM.store_torrent(data)
    seeder = BL.Seeder(data, show)
    root = og_tmp / "dl" / "bt"
    try:
        BL.run_engine(BL.bt_spec(magnet, root, peers=[seeder.peer]))
        n = len(bt_session.opened)
        ev, _ = BL.run_engine(BL.bt_spec(magnet, root, peers=[seeder.peer]))
        assert len(bt_session.opened) == n, "no session for a torrent that is there already"
        assert [s for s, _ in _files(ev)] == ["skip"] * 3 and ev.of("transfer")[-1]["state"] == "finished"
        (root / "show" / "sub" / "b.mkv").unlink()
        ev2, _ = BL.run_engine(BL.bt_spec(magnet, root, peers=[seeder.peer]))
    finally:
        seeder.close()
    assert sorted((s, Path(p).name) for s, p in _files(ev2)) == [("ok", "b.mkv"), ("skip", "a.mkv"),
                                                                  ("skip", "c.exe")]
    assert not (root / "show (2)").exists(), "the gap is filled in place"
    _same(root, show, ev2)


def test_a_name_that_is_taken_gets_2_and_never_merges(og_tmp, show):
    data = BL.make_torrent(show, "show", "v1")
    root = og_tmp / "dl" / "bt"
    (root / "show").mkdir(parents=True)
    (root / "show" / "mine.txt").write_text("the user's own", "utf-8")
    seeder = BL.Seeder(data, show)
    try:
        ev, _ = BL.run_engine(BL.bt_spec(BL.magnet_of(data), root, peers=[seeder.peer]))
    finally:
        seeder.close()
    assert all(Path(p).parent.name in ("show (2)", "sub") for _, p in _files(ev))
    assert sorted(p.name for p in (root / "show").iterdir()) == ["mine.txt"]
    assert TM.load_state(TM.read_torrent(data).ident)["final"] == "show (2)"


def test_unsafe_names_are_cleaned_on_disk(og_tmp):
    """Names this policy changes: a right-to-left override (libtorrent's own parser drops it as well, so its seeder
    keeps the file under the clean name) and a name too long for the longer .incomplete path - the engine renames the
    files before the move."""
    rlo = "clip\u202e4pm.txt"                         # (shown reversed: 「clipxt.mp4」)
    # (the seeder's path fits 260, the .incomplete one does not; the temp root may be long)
    long = "L" * min(186, 250 - len(str(og_tmp / "s" / "t"))) + ".bin"
    src = BL.payload(og_tmp / "s", {"t/clip4pm.txt": 1000, f"t/{long}": 2000})
    raw = TM.bdecode(BL.make_torrent(src, "t"))
    for f in raw[b"info"][b"files"]:
        if f[b"path"] == [b"clip4pm.txt"]:
            f[b"path"] = [rlo.encode("utf-8")]
    raw[b"info"][b"name"] = "t\u202e".encode("utf-8")      # (the torrent's own name too: shown as \u300ct\ufffd\u300d)
    data = TM.bencode(raw)
    assert any("\u202e" in "/".join(f.path) for f in TM.read_torrent(data).files)
    seeder = BL.Seeder(data, src)
    try:
        root = og_tmp / "dl" / "bt"
        ev, _ = BL.run_engine(BL.bt_spec(BL.magnet_of(data), root, peers=[seeder.peer]))
    finally:
        seeder.close()
    names = sorted(Path(p).name for _, p in _files(ev))
    assert not ev.of("error") and "clip4pm.txt" in names
    assert all("\u202e" not in n for n in names) and all(len(p) < 260 for _, p in _files(ev))
    assert any(n.endswith(".bin") and len(n) < len(long) for n in names)
    assert "调整了种子里的文件名" in ev.logs()
    # (v0.14 review bt-1: the torrent's own name shows its hidden characters as 「�」, the README's promise)
    assert {e["name"] for e in ev.of("transfer")} == {"t\ufffd"} and "\u202e" not in ev.logs()
    assert "已改名：t\\u202e/clip\\u202e4pm.txt → t/clip4pm.txt" in ev.logs(), "the note says what it was, visibly"
    assert all(Path(p).relative_to(root).parts[0] == "t" for _, p in _files(ev))
    assert BE._shown("a\u202eb\x01c\u200bd\u2066e\u200df") == "a\ufffdb\ufffdc\ufffdd\ufffde\u200df", \
        "ZWJ stays (emoji, Indic words)"


def test_chinese_names_in_a_chinese_bt_folder(og_tmp):
    """Non-ASCII names everywhere (the torrent, its folders, the seeder's and our BT folder): libtorrent's paths on
    Windows, the move and the 「 (2)」 rule."""
    src = BL.payload(og_tmp / "源", {"我的合集/第一集 「测试」.mkv": 2 * MB + 3, "我的合集/字幕/简体.srt": 1000})
    data = BL.make_torrent(src, "我的合集", "v1")
    root = og_tmp / "下载" / "bt"
    (root / "我的合集").mkdir(parents=True)                       # (taken: the torrent goes to 「我的合集 (2)」)
    seeder = BL.Seeder(data, src)
    try:
        ev, _ = BL.run_engine(BL.bt_spec(BL.magnet_of(data), root, peers=[seeder.peer]))
    finally:
        seeder.close()
    assert not ev.of("error") and len(_files(ev)) == 2
    assert all(Path(p).parent.name in ("我的合集 (2)", "字幕") for _, p in _files(ev))
    for _, p in _files(ev):
        rel = Path(p).relative_to(root / "我的合集 (2)")
        assert BL.digest(Path(p)) == BL.digest(src / "我的合集" / rel)
    assert TM.load_state(TM.read_torrent(data).ident)["final"] == "我的合集 (2)"
    assert ev.of("transfer")[-1]["name"] == "我的合集" and "已取到种子信息：我的合集 · 2 个文件" in ev.logs()


def test_a_symlink_entry_is_never_created(og_tmp, show):
    data = BL.make_torrent(show, "show", "v1")
    raw = TM.bdecode(data)
    info = raw[b"info"]
    info[b"files"] = list(info[b"files"]) + [{b"length": 0, b"path": [b"link"], b"attr": b"l",
                                              b"symlink path": [b"..", b"..", b"Windows"]}]
    bad = TM.bencode({b"info": info})
    magnet = TM.store_torrent(bad)
    seeder = BL.Seeder(bad, show)
    try:
        root = og_tmp / "dl" / "bt"
        ev, _ = BL.run_engine(BL.bt_spec(magnet, root, peers=[seeder.peer]))
    finally:
        seeder.close()
    assert not ev.of("error") and len(_files(ev)) == 3
    assert not any(p.name == "link" or p.is_symlink() for p in root.rglob("*"))


def test_dry_runs_write_nothing_and_a_magnet_never_joins_a_swarm(og_tmp, show, fresh_appdata):
    data = BL.make_torrent(show, "show", "v1")
    magnet = TM.store_torrent(data)
    before = sorted(p.name for p in (fresh_appdata / "bt").rglob("*"))
    root = og_tmp / "dl" / "bt"
    n = len(bt_session.opened)
    ev, _ = BL.run_engine(BL.bt_spec(magnet, root, dry_run=True))
    assert [(e["status"], e.get("dry_run")) for e in ev.of("file")] == [("ok", True)] * 3
    assert all(e["msg"] == "dry-run" and e["path"].startswith(str(root / "show")) for e in ev.of("file"))
    assert "试运行：show · 3 个文件" in ev.logs() and "（3 MB）" in ev.logs()
    ev2, _ = BL.run_engine(BL.bt_spec("magnet:?xt=urn:btih:" + "ab" * 20 + "&dn=x&tr=udp%3A%2F%2F127.0.0.1%3A1",
                                      root, dry_run=True))
    assert not ev2.of("file") and not ev2.of("error") and "不加入 BT 网络" in ev2.logs()
    assert len(bt_session.opened) == n, "no session at all"
    assert not root.exists() and sorted(p.name for p in (fresh_appdata / "bt").rglob("*")) == before


def test_no_metadata_and_no_progress_end_permanent(og_tmp, show, monkeypatch):
    monkeypatch.setattr(BE, "MINUTE", 1.0)
    root = og_tmp / "dl" / "bt"
    ev, _ = BL.run_engine(BL.bt_spec("magnet:?xt=urn:btih:" + "cd" * 20, root, meta_minutes=1))
    err = ev.of("error")
    assert len(err) == 1 and err[0]["kind"] == ErrorKind.PERMANENT.value
    assert err[0]["msg"] == BE.META_TIMEOUT.format(n=1) and not err[0]["need_login"]
    src = BL.payload(og_tmp / "src", {"big/a.bin": 24 * MB})
    data = BL.make_torrent(src, "big", "v1", piece=1 * MB)
    seeder = BL.Seeder(data, src, up_kb=2 * 1024)
    state = {"closed": False}

    def drop(ev):
        if not state["closed"] and BL.downloaded(ev) >= 2 * MB:
            seeder.close()
            state["closed"] = True
        return False

    ev2, _ = BL.run_engine(BL.bt_spec(BL.magnet_of(data), root, peers=[seeder.peer], stall_minutes=1),
                           stop_when=drop, timeout=60)
    if not state["closed"]:
        seeder.close()
    err = ev2.of("error")
    assert len(err) == 1 and err[0]["kind"] == "permanent" and err[0]["msg"].startswith("1 分钟没有任何")
    assert TM.resume_path(TM.read_torrent(data).ident).is_file(), "what arrived is kept for 重试"


def test_the_upload_cap_holds_while_it_downloads_and_ends_at_completion(og_tmp):
    src = BL.payload(og_tmp / "src", {"big/a.bin": 24 * MB})
    data = BL.make_torrent(src, "big", "v1", piece=256 * 1024)
    seeder = BL.Seeder(data, src, up_kb=3 * 1024)
    root = og_tmp / "dl" / "bt"
    spec = BL.bt_spec(BL.magnet_of(data), root, peers=[seeder.peer], up_kb=256)
    other: dict = {}

    def join(ev):
        if "ses" not in other and BL.downloaded(ev) >= 4 * MB and bt_session.opened:
            engine = bt_session.opened[-1]
            L = BL.lt()
            ses = bt_session.open_session(BL.QUIET, loopback=True)
            p = L.add_torrent_params()
            p.ti = L.torrent_info(L.bdecode(data))
            p.save_path = str(og_tmp / "other")
            p.flags = int(p.flags) & ~int(L.torrent_flags.auto_managed) & ~int(L.torrent_flags.paused)
            h = ses.ses.add_torrent(p)
            h.connect_peer((BL.LOOP, engine.ses.listen_port()))
            other.update(ses=ses, h=h, t0=time.monotonic())
        return False

    try:
        ev, _ = BL.run_engine(spec, stop_when=join, timeout=90)
        assert not ev.of("error") and "ses" in other
        got = other["h"].status().total_payload_download
        secs = time.monotonic() - other["t0"]
        assert got > 0 and got / secs <= 256 * 1024 * 1.25, f"{got / secs / 1024:.0f} KB/s from a 256 KB/s cap"
        before = other["h"].status().total_payload_download
        time.sleep(1.5)
        assert other["h"].status().total_payload_download == before, "no upload after completion"
        up = ev.of("transfer")[-1]["uploaded"]
        assert 0 < up and up >= got - 600 * 1024, "libtorrent's upload total may miss its last second (<= the cap)"
    finally:
        if "ses" in other:
            other["ses"].close()
        seeder.close()


def test_a_magnet_finds_its_peers_through_a_local_tracker(og_tmp, show):
    """No peer is given: the seeders announce to an HTTP tracker on 127.0.0.1 (DHT off) and the magnet names it."""
    data = BL.make_torrent(show, "show", "v1")
    trk = BL.MiniTracker()
    seeders = [BL.Seeder(data, show, up_kb=2 * 1024) for _ in range(2)]
    try:
        for s in seeders:
            s.handle.add_tracker({"url": trk.url, "tier": 0})
            s.handle.force_reannounce()
        ih = TM.read_torrent(data).ident
        assert _until(lambda: trk.announces[ih] >= 2, 20)
        root = og_tmp / "dl" / "bt"
        ev, _ = BL.run_engine(BL.bt_spec(BL.magnet_of(data, trackers=[trk.url]), root))
    finally:
        for s in seeders:
            s.close()
        trk.close()
    assert not ev.of("error") and len(_files(ev)) == 3 and trk.announces[ih] >= 3
    _same(root, show, ev)


def test_a_private_magnet_keeps_its_trackers_after_a_restart(og_tmp, show, monkeypatch):
    """A private torrent's metadata kept from its magnet (``bt\\torrents``: the info dict, which names no tracker) -
    its own trackers are the magnet's.  The next start (here without resume data, as after a crash in its first 30 s)
    still announces to them and finishes.  (libtorrent peers never send a private torrent's metadata, so it is put in
    place as the engine keeps it.)"""
    from cozone.engines import bt_storage

    data = BL.make_torrent(show, "show", "v1", private=True)
    ih = TM.read_torrent(data).ident
    bt_storage.store_metadata(ih, BL.lt().torrent_info(BL.lt().bdecode(data)).info_section())
    kept = TM.read_torrent(TM.torrent_path(ih))
    assert kept.ident == ih and kept.private and not kept.trackers
    trk = BL.MiniTracker()
    seeders = [BL.Seeder(data, show, up_kb=1024) for _ in range(2)]
    trackers: list = []
    real_add = bt_session.BtSession.add_torrent

    def add(self, atp):
        if all(self is not s.session for s in seeders):
            trackers.append(list(atp.trackers) + [a.url for a in (atp.ti.trackers() if atp.ti else [])])
        return real_add(self, atp)

    monkeypatch.setattr(bt_session.BtSession, "add_torrent", add)
    try:
        for s in seeders:
            s.handle.add_tracker({"url": trk.url, "tier": 0})
            s.handle.force_reannounce()
        assert _until(lambda: trk.announces[ih] >= 2, 20)
        root = og_tmp / "dl" / "bt"
        ev, _ = BL.run_engine(BL.bt_spec(BL.magnet_of(data, trackers=[trk.url]), root), timeout=40)
    finally:
        for s in seeders:
            s.close()
        trk.close()
    assert trackers == [[trk.url]], trackers
    assert not ev.of("error") and len(_files(ev)) == 3 and trk.announces[ih] >= 3
    _same(root, show, ev)


def _until(pred, timeout: float) -> bool:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if pred():
            return True
        time.sleep(0.05)
    return pred()


def test_a_synced_bt_folder_gets_a_warning(og_tmp, show):
    data = BL.make_torrent(show, "show", "v1")
    seeder = BL.Seeder(data, show)
    try:
        root = og_tmp / "OneDrive" / "bt"
        ev, _ = BL.run_engine(BL.bt_spec(BL.magnet_of(data), root, peers=[seeder.peer]))
    finally:
        seeder.close()
    warn = [e["msg"] for e in ev.of("log") if e.get("level") == "warn"]
    assert any(m.startswith("BT 保存位置在 OneDrive 同步的文件夹里") for m in warn) and not ev.of("error")


def test_a_folder_synced_by_an_unnamed_service_has_its_own_wording(og_tmp, monkeypatch):
    """A folder only its cloud files attributes give away (no service name): 「一个云同步文件夹」, never 「在 同步文件夹
    同步的文件夹里」."""
    from cozone.engines import bt_storage

    monkeypatch.setattr(bt_storage, "sync_folder", lambda path, environ=None: bt_storage.SYNC_ANY)
    src = BL.payload(og_tmp / "src", {"one.bin": 40_000})
    data = BL.make_torrent(src, "one.bin", "v1", piece=16384)
    root = og_tmp / "dl" / "bt"
    seeder = BL.Seeder(data, src)
    try:
        ev, _ = BL.run_engine(BL.bt_spec(BL.magnet_of(data), root, peers=[seeder.peer]))
    finally:
        seeder.close()
    warn = [e["msg"] for e in ev.of("log") if e.get("level") == "warn"]
    assert warn == [BE.SYNC_WARN_ANY.format(path=str(root))] and not ev.of("error")
    assert warn[0].startswith("BT 保存位置在一个云同步文件夹里（") and "同步文件夹 同步" not in warn[0]


class _Status:
    """A torrent_status stand-in for ``_Run._report``."""

    def __init__(self, lt, **kw):
        self.has_metadata = True
        self.state = lt.torrent_status.states.checking_files
        self.total_wanted, self.total_wanted_done, self.progress_ppm = 1000, 100, 370_000
        self.download_payload_rate = self.upload_payload_rate = self.all_time_upload = 0
        self.num_peers = self.num_seeds = 0
        self.__dict__.update(kw)


class _Ses:
    def __init__(self, lt):
        self.lt = lt

    def hint(self) -> str:
        return ""


@pytest.mark.parametrize("state, done", [("checking_files", 370), ("checking_resume_data", 100),
                                         ("downloading", 100)])
def test_the_check_reports_its_own_progress(og_tmp, state, done):
    """「校验 N%」: while libtorrent checks the files, ``done`` is the check's progress (pieces looked at), not
    the share of the data found good so far; the quick look at the resume data and the download keep the verified
    bytes."""
    import libtorrent as lt

    from cozone.core.events import Emitter

    ev = BL.Events()
    run = BE._Run(BL.bt_spec("magnet:?xt=urn:btih:" + "ab" * 20, og_tmp / "bt"), Emitter(ev))
    run.session = _Ses(lt)
    st = _Status(lt, state=getattr(lt.torrent_status.states, state))
    run._report(st, "checking" if state.startswith("checking") else "downloading")
    (x,) = ev.of("transfer")
    assert (x["done"], x["total"]) == (done, 1000)


def test_a_magnet_whose_metadata_is_too_big_says_so(og_tmp, monkeypatch):
    """Metadata above libtorrent's limit (10 MB, as a .torrent): libtorrent tells it only in a peer log line, which the
    engine reads while it waits for the metadata - the task ends PERMANENT with that reason, not 「没有可用的节点」."""
    import os as _os

    import libtorrent as lt

    monkeypatch.setattr(BE, "META_BIG_WAIT", 1.0)
    n = 11 * 1024 * 1024 // 20                           # piece hashes: an info dict of about 11 MB
    info = {b"name": b"big.bin", b"piece length": 16384, b"length": n * 16384, b"pieces": _os.urandom(20 * n)}
    raw = TM.bencode({b"info": info})
    ti = lt.torrent_info(lt.bdecode(raw))
    seeder = bt_session.open_session(BL.QUIET, loopback=True)
    p = lt.add_torrent_params()
    p.ti = ti
    p.save_path = str(og_tmp / "seed")                   # (seed mode, no payload: only the metadata is asked for)
    p.flags = (int(p.flags) | int(lt.torrent_flags.seed_mode)) & ~int(lt.torrent_flags.auto_managed) \
        & ~int(lt.torrent_flags.paused)
    seeder.add_torrent(p)
    root = og_tmp / "dl" / "bt"
    try:
        spec = BL.bt_spec(f"magnet:?xt=urn:btih:{ti.info_hashes().v1}", root,
                          peers=[f"{BL.LOOP}:{seeder.ses.listen_port()}"])
        ev, _ = BL.run_engine(spec, timeout=60)
    finally:
        seeder.close()
    err = ev.of("error")
    assert len(err) == 1 and err[0]["kind"] == "permanent", ev.lines[-20:]
    assert err[0]["msg"] == BE.META_TOO_BIG.format(size="11 MB")
    warn = [e["msg"] for e in ev.of("log") if e.get("level") == "warn"]
    assert BE.META_BIG_SEEN.format(size="11 MB", wait=1) in warn
    assert not ev.of("file") and not list(root.rglob("*.bin"))


@pytest.mark.parametrize("alert", ["dropped", "late"])
def test_a_dropped_metadata_alert_is_made_up_for_by_the_status_loop(og_tmp, show, monkeypatch, alert):
    """The metadata arrived but its alert never came (a full alert queue drops alerts): the status loop applies the
    metadata itself - the safe layout, the stored .torrent, the files under their names.  ``late``: the loop applied
    it before its alert was popped, and the alert then changes nothing (applied once)."""
    real = BE._Run.on_alert

    def on_alert(self, a):
        if type(a).__name__ != "metadata_received_alert":
            real(self, a)
        elif alert == "late":
            if self.info is None:
                self.on_metadata()              # (what the status loop does when it sees the metadata first)
            real(self, a)

    monkeypatch.setattr(BE._Run, "on_alert", on_alert)
    data = BL.make_torrent(show, "show", "v1")
    seeder = BL.Seeder(data, show, up_kb=4 * 1024)
    root = og_tmp / "dl" / "bt"
    try:
        ev, _ = BL.run_engine(BL.bt_spec(BL.magnet_of(data), root, peers=[seeder.peer]))
    finally:
        seeder.close()
    assert not ev.of("error") and len(_files(ev)) == 3, ev.lines[-20:]
    _same(root, show, ev)
    assert TM.torrent_path(TM.read_torrent(data).ident).is_file()
    assert sum("已取到种子信息" in e["msg"] for e in ev.of("log")) == 1, "applied once"


def test_bt_selftest(og_tmp):
    out = BE.bt_selftest(og_tmp, size=8 * MB)
    assert out["ok"] is True and out["note"] == "" and out["version"].startswith("2.0.15")
    assert out["bytes"] >= 8 * MB and 0 < out["seconds"] < 60
    assert not list(og_tmp.glob("og-bt-selftest-*")), "the selftest removed its files"


@pytest.mark.parametrize("delayed_reads", [0, 3], ids=["normal", "delayed-listener"])
def test_bt_selftest_waits_for_real_native_listener(og_tmp, monkeypatch, delayed_reads):
    """Real native sessions: hide startup's listen port briefly, never weaken the 64 MiB/60 s probe."""
    import json
    import tempfile

    original = bt_session.open_session
    sessions, observations, connections = [], [], []

    class Session:
        def __init__(self, real):
            self.real, self.index, self.handle = real, len(sessions), None
            self.ses = self
            sessions.append(self)

        def __getattr__(self, name):
            return getattr(self.real, name)

        def listen_port(self):
            actual = int(self.real.ses.listen_port())
            count = sum(row["session"] == self.index for row in observations)
            shown = 0 if self.index == 0 and count < delayed_reads else actual
            observations.append(dict(session=self.index, actual=actual, shown=shown))
            return shown

        def is_listening(self):
            return self.real.ses.is_listening()

        def add_torrent(self, params):
            self.handle = self.real.add_torrent(params)
            if self.index == 0:
                return self.handle
            real_handle = self.handle

            class Handle:
                def __getattr__(self, name):
                    return getattr(real_handle, name)

                def connect_peer(self, endpoint):
                    connections.append(dict(endpoint=endpoint,
                        seed_native_port=int(sessions[0].real.ses.listen_port()),
                        seed_is_seeding=bool(sessions[0].handle.status().is_seeding)))
                    return real_handle.connect_peer(endpoint)

            return Handle()

    monkeypatch.setattr(bt_session, "open_session", lambda *args, **kwargs: Session(original(*args, **kwargs)))
    result = BE.bt_selftest(og_tmp, size=64 * MB)
    evidence = dict(delayed_reads=delayed_reads, result=result, observations=observations, connections=connections)
    artifact = Path(tempfile.mkdtemp(prefix="v0261-bt-selftest-", dir=og_tmp.parent)) / "result.json"
    artifact.write_text(json.dumps(evidence, indent=2) + "\n", "utf-8")
    assert result["ok"] is True and result["bytes"] >= 64 * MB, (str(artifact), evidence)
    assert connections and all(row["endpoint"][1] > 0 and row["seed_is_seeding"] for row in connections), evidence
    if delayed_reads:
        assert sum(row["shown"] == 0 for row in observations if row["session"] == 0) >= delayed_reads
    assert all(session.real.ses is None for session in sessions)
    assert not list(og_tmp.glob("og-bt-selftest-*"))


@pytest.mark.parametrize("ready_at_deadline", [False, True], ids=["never-ready", "expired-ready"])
def test_bt_selftest_never_ready_spends_one_total_deadline(og_tmp, monkeypatch, ready_at_deadline):
    """Pure clock/native stand-ins verify startup cannot reset the 60 s budget or connect to port zero."""
    from types import SimpleNamespace

    clock, sessions, connections = [0.0], [], []

    def advance(seconds):
        clock[0] += seconds

    class Session:
        def __init__(self):
            advance(30 if ready_at_deadline else 10)  # session startup spends the same total budget
            self.ses, self.closed = self, False
            sessions.append(self)

        def add_torrent(self, params):
            return SimpleNamespace(status=lambda: SimpleNamespace(is_seeding=ready_at_deadline, is_finished=False,
                total_payload_download=0, total_wanted_done=0), connect_peer=connections.append)

        def alerts(self):
            return []

        def listen_port(self):
            return 45123 if ready_at_deadline else 0

        def is_listening(self):
            return ready_at_deadline

        def wait(self, milliseconds):
            advance(milliseconds / 1000)

        def close(self):
            self.closed, self.ses = True, None

    fake = SimpleNamespace(file_storage=lambda: None, add_files=lambda *a: None,
        create_torrent=lambda *a: SimpleNamespace(generate=lambda: {}), set_piece_hashes=lambda *a: None,
        bencode=lambda data: b"fixture", bdecode=lambda data: data, torrent_info=lambda data: data,
        add_torrent_params=lambda: SimpleNamespace(flags=0),
        torrent_flags=SimpleNamespace(seed_mode=1, auto_managed=2, paused=4))
    monkeypatch.setattr(bt_session, "libtorrent", lambda: fake)
    monkeypatch.setattr(bt_session, "open_session", lambda *a, **kw: Session())
    monkeypatch.setattr(BE, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=advance))
    result = BE.bt_selftest(og_tmp, size=1)
    assert result["ok"] is False and result["bytes"] == 0 and "未就绪" in result["note"]
    assert 60 <= result["seconds"] < 60.1 and connections == [], result
    assert len(sessions) == 2 and all(session.closed for session in sessions)
    assert not list(og_tmp.glob("og-bt-selftest-*"))


def test_keep_awake_asks_windows_and_lets_go(monkeypatch):
    import ctypes

    seen: list = []
    monkeypatch.setattr(ctypes.windll.kernel32, "SetThreadExecutionState",
                        lambda flags: seen.append(flags) or 0x80000000, raising=False)
    assert REAL_KEEP_AWAKE(True) and REAL_KEEP_AWAKE(False)
    assert seen == [0x80000001, 0x80000000], "ES_CONTINUOUS | ES_SYSTEM_REQUIRED, then ES_CONTINUOUS alone"
