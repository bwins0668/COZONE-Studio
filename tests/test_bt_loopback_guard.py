"""v0.14 G2: the loopback rule of engines/bt_session.py - the round's network isolation for libtorrent's native sockets
(the suite's socket guard covers Python sockets of the pytest process only).

* a child the suite starts without ``OG_BT_LOOPBACK`` gets no session from the real factory, and a real ``--worker``
  of a BT task ends with that refusal;
* with the switch: DHT / LSD / UPnP / NAT-PMP, bootstrap nodes, a tracker / web seed / peer / proxy off 127.0.0.1,
  another listen or outgoing interface - every one refused, never quietly fixed (also a task with the default
  settings); torrent_meta finds every endpoint libtorrent's magnet parser finds, and what libtorrent itself reads from
  a .torrent or resume data is checked again when the torrent is added;
* the IP filter and the alert audit of a loopback session; every ``libtorrent.session`` of the code base comes from
  the factory;
* what a normal session gets (IPv4 only, direct, payload-only upload cap, caps for the local network too ...), the DHT
  nodes file (nodes only, never the node id), the bottleneck hints."""
from __future__ import annotations

import ast
import json
import subprocess
import sys
import types
from pathlib import Path

import pytest

import bt_local as BL
import native_deps
from cozone.core import torrent_meta as TM
from cozone.core.events import parse_line
from cozone.core.models import TaskOptions, TaskSpec
from cozone.engines import bt_session as B

pytestmark = pytest.mark.bt_open

ROOT = Path(__file__).resolve().parent.parent
MAGNET = "magnet:?xt=urn:btih:" + "ab" * 20 + "&dn=t"


def _child(code: str, env: dict) -> str:
    p = subprocess.run([sys.executable, "-X", "utf8", "-c", code], env=env, capture_output=True, timeout=120,
                       cwd=str(ROOT))
    return p.stdout.decode("utf-8", "replace") + p.stderr.decode("utf-8", "replace")


@native_deps.requires_libtorrent
def test_a_child_without_the_switch_gets_no_session_from_the_factory(child_env):
    code = ("from cozone.engines import bt_session as B\n"
            "try:\n"
            "    s = B.open_session({'dht': False, 'lsd': False, 'upnp': False}, loopback=True)\n"
            "    print('OPENED', s.ses.listen_port())\n"
            "    s.close()\n"
            "except B.LoopbackRefused as e:\n"
            "    print('REFUSED', e)\n")
    env = child_env()
    assert env.get("PYTEST_CURRENT_TEST") and env.pop(B.LOOPBACK_ENV) == "1"
    out = _child(code, env)
    assert out.startswith("REFUSED") and "PYTEST_CURRENT_TEST" in out, out
    assert _child(code, child_env()).startswith("OPENED"), "with the switch a loopback session opens"


def _worker(spec: TaskSpec, env: dict) -> tuple[int, list]:
    p = subprocess.run([sys.executable, "-X", "utf8", "-m", "cozone", "--worker"], input=spec.to_json().encode(),
                       env=env, capture_output=True, timeout=120, cwd=str(ROOT))
    out = p.stdout.decode("utf-8", "replace")
    assert "Fatal Python error" not in out + p.stderr.decode("utf-8", "replace")
    return p.returncode, [parse_line(ln) for ln in out.splitlines() if ln.strip()]


@native_deps.requires_libtorrent
def test_a_real_worker_without_the_switch_ends_refused(child_env, og_tmp):
    spec = BL.bt_spec(MAGNET, og_tmp / "bt")
    env = child_env(og_tmp / "appdata")
    env.pop(B.LOOPBACK_ENV)
    rc, evs = _worker(spec, env)
    err = [e for e in evs if e.get("t") == "error"]
    assert rc == 0 and len(err) == 1 and err[0]["kind"] == "permanent" and "BT 会话被拒绝" in err[0]["msg"]
    assert evs[-1]["t"] == "done" and not [e for e in evs if e.get("t") == "transfer"]


@native_deps.requires_libtorrent
@pytest.mark.parametrize("change", [{"dht": True}, {"lsd": True}, {"upnp": True}])
def test_with_the_switch_every_far_reaching_feature_is_refused(change):
    with pytest.raises(B.LoopbackRefused):
        B.open_session({**BL.QUIET, **change})
    with pytest.raises(B.LoopbackRefused):
        B.open_session({**BL.QUIET, **change}, loopback=True)


@native_deps.requires_libtorrent
@pytest.mark.parametrize("kw", [
    {"endpoints": ["udp://tracker.opentrackr.org:1337/announce"]}, {"endpoints": ["http://10.0.0.2:80/announce"]},
    {"endpoints": ["10.0.0.3:6881"]}, {"endpoints": ["localhost:6881"]}, {"endpoints": ["[::1]:6881"]},
    {"extra": {"listen_interfaces": "0.0.0.0:0"}}, {"extra": {"listen_interfaces": "127.0.0.1:0,[::]:0"}},
    {"extra": {"outgoing_interfaces": ""}}, {"extra": {"dht_bootstrap_nodes": "router.bittorrent.com:6881"}},
    {"extra": {"enable_natpmp": True}},
    # (hosts Python's URL parser and libtorrent's read differently: user info, a query or fragment before the path)
    {"endpoints": ["udp://far.example@127.0.0.1:80/announce"]}, {"endpoints": ["http://127.0.0.1:80?x@far.example:81/"]},
    {"endpoints": ["http://127.0.0.1#@far.example/announce"]}, {"endpoints": ["http://127.0.0.1\\@far.example/a"]},
    # (a proxy or an I2P router is a host the session would contact too)
    {"extra": {"proxy_type": 2, "proxy_hostname": "far.example", "proxy_port": 1080}},
    {"extra": {"i2p_hostname": "far.example"}}])
def test_with_the_switch_every_far_address_is_refused(kw):
    with pytest.raises(B.LoopbackRefused):
        B.open_session(BL.QUIET, **kw)


def test_an_at_sign_after_the_path_is_no_user_info():
    assert B.endpoint_host("http://127.0.0.1:80/announce?k=a@b") == "127.0.0.1"
    assert B.endpoint_host("udp://far.example@127.0.0.1:80/a") == "far.example@127.0.0.1:80"
    B.check_session(listen="127.0.0.1:0", outgoing="127.0.0.1", dht=False, lsd=False, upnp=False, natpmp=False,
                    endpoints=["http://127.0.0.1:80/announce?k=a@b", "127.0.0.1:6881"])


# magnets whose trackers / web seeds / peers libtorrent's own parser finds: torrent_meta must find them all (the
# loopback rule checks torrent_meta's lists before the session exists)
H = "ab" * 20
TRICKY = [f"magnet:?xt=urn:btih:{H}&tr.=udp://far.example:80", f"magnet:?xt=urn:btih:{H}&tr.12345=udp://far.example:80",
          f"magnet:?xt=urn:btih:{H}&TR=http://far.example/a&Tr.2=udp://far2.example:1",
          f"magnet:?xt=urn:btih:{H}&ws.=http://far.example/w&WS.7=http://far2.example/w",
          f"magnet:?xt=urn:btih:{H}&X.PE=10.0.0.1:80&x.pe=10.0.0.2:81&x.pe.1=10.0.0.3:82",
          f"magnet:?xt=urn:btih:{H}&dn=a%26b&tr=udp%3A%2F%2Ffar.example%3A80%2Fa&ws=http%3A%2F%2Ffar.example%2Fx"]


@native_deps.requires_libtorrent
@pytest.mark.parametrize("uri", TRICKY)
def test_torrent_meta_finds_every_endpoint_libtorrents_parser_finds(uri):
    import libtorrent as lt

    m = TM.parse_magnet(uri)
    theirs = lt.parse_magnet_uri(uri)
    assert set(theirs.trackers) <= set(m.trackers) and set(theirs.url_seeds) <= set(m.web_seeds), (m, uri)
    assert {f"{h}:{p}" for h, p in theirs.peers} <= set(m.peers), (m, uri)
    with pytest.raises(B.LoopbackRefused):
        B.check_session(listen="127.0.0.1:0", outgoing="127.0.0.1", dht=False, lsd=False, upnp=False, natpmp=False,
                        endpoints=m.trackers + m.web_seeds + m.peers)
    given = lt.parse_magnet_uri(TM.magnet_uri(m))                   # (what the engine hands libtorrent)
    assert list(given.trackers) == m.trackers and list(given.url_seeds) == m.web_seeds
    assert str(given.info_hashes.v1) == m.btih and not list(given.peers)


def _ti(top: dict):
    import libtorrent as lt

    info = {"name": "x.bin", "piece length": 16384, "pieces": b"\x11" * 20, "length": 5}
    return lt.torrent_info(lt.bdecode(TM.bencode({**top, "info": info})))


@native_deps.requires_libtorrent
@pytest.mark.parametrize("top", [
    {"announce-list": [b"udp://127.0.0.1:1/a"], "announce": b"udp://far.example:80/a"},     # (a broken list: announce)
    {"httpseeds": [b"http://far.example/seed"]}, {"url-list": b"http://far.example/ws"},
    {"nodes": [[b"far.example", 6881]]}], ids=["announce-behind-a-broken-list", "httpseeds", "url-list", "nodes"])
def test_what_libtorrent_reads_from_a_torrent_is_checked_when_it_is_added(top, og_tmp):
    """torrent_meta does not read every key libtorrent takes from a .torrent: the session checks libtorrent's own
    reading before the torrent is added, and adds nothing."""
    import libtorrent as lt

    s = B.open_session(BL.QUIET)
    try:
        p = lt.add_torrent_params()
        p.ti = _ti(top)
        p.save_path = str(og_tmp)
        assert any("far.example" in e for e in B.torrent_endpoints(p))
        with pytest.raises(B.LoopbackRefused, match="far.example"):
            s.add_torrent(p)
        assert not s.ses.get_torrents(), "nothing was added"
        ok = lt.add_torrent_params()
        ok.ti = _ti({"announce": b"udp://127.0.0.1:1/a"})
        ok.save_path = str(og_tmp)
        ok.flags = (int(ok.flags) | int(lt.torrent_flags.paused)) & ~int(lt.torrent_flags.auto_managed)
        s.add_torrent(ok)
        assert len(s.ses.get_torrents()) == 1
    finally:
        s.close()


@native_deps.requires_libtorrent
def test_resume_data_of_another_session_is_checked_too(og_tmp):
    import libtorrent as lt

    p = lt.add_torrent_params()
    p.ti = _ti({})
    p.trackers = ["udp://far.example:1/a"]
    p.peers = [("10.0.0.7", 6881)]
    resumed = lt.read_resume_data(lt.write_resume_data_buf(p))
    resumed.save_path = str(og_tmp)
    assert {"udp://far.example:1/a", "10.0.0.7:6881"} <= set(B.torrent_endpoints(resumed))
    s = B.open_session(BL.QUIET)
    try:
        with pytest.raises(B.LoopbackRefused):
            s.add_torrent(resumed)
        assert not s.ses.get_torrents()
    finally:
        s.close()
    assert B.torrent_endpoints(types.SimpleNamespace(peers=[("::1", 5)], dht_nodes=[("h", 6)])) == ["[::1]:5", "h:6"]
    B.check_endpoints(["udp://far.example:1/a"], env={})          # (a normal run: no switch, no check)
    with pytest.raises(B.LoopbackRefused):
        B.check_endpoints([], env={B.PYTEST_ENV: "x"})


@native_deps.requires_libtorrent
def test_tasks_that_would_reach_out_are_refused_not_fixed(og_tmp, fresh_appdata, monkeypatch):
    """A task with the default BT settings (DHT / PEX / LSD on, as for ``--cli`` and a GUI with defaults) and a magnet
    with a public tracker: the engine's session is refused - the integration tests must turn them off."""
    from cozone.engines import base
    from cozone.engines import bt_engine as BE

    monkeypatch.setattr(BE, "keep_awake", lambda on: True)
    monkeypatch.setattr(base, "DRY_RUN", False)
    n = len(B.opened)
    cli = TaskSpec(url=MAGNET, platform="bt", kind="single", out_dir=str(og_tmp / "bt"), options=TaskOptions())
    ev, _ = BL.run_engine(cli)
    tracker = BL.bt_spec(MAGNET + "&tr=udp%3A%2F%2Ftracker.opentrackr.org%3A1337%2Fannounce", og_tmp / "bt")
    ev2, _ = BL.run_engine(tracker)
    for e in (ev, ev2):
        err = e.of("error")
        assert len(err) == 1 and err[0]["kind"] == "permanent" and "BT 会话被拒绝" in err[0]["msg"]
        assert not e.of("transfer")
    assert len(B.opened) == n, "no session was made"


@native_deps.requires_libtorrent
def test_a_loopback_session_filters_and_audits_every_address():
    s = B.open_session(BL.QUIET)
    try:
        f = s.ses.get_ip_filter()
        assert f.access("127.0.0.1") == 0 and f.access("10.0.0.1") == 1 and f.access("8.8.8.8") == 1
        assert f.access("::1") == 1, "IPv6 is never used"
        ok = types.SimpleNamespace(endpoint=("127.0.0.1", 5), local_endpoint=("0.0.0.0", 0), url="")
        s.audit(ok)
        assert s.addresses == {"127.0.0.1"} and not s.violations
        far = type("peer_connect_alert", (), {"endpoint": ("10.0.0.9", 6881)})()
        with pytest.raises(B.LoopbackRefused, match="10.0.0.9"):
            s.audit(far)
        assert "10.0.0.9" in s.addresses
    finally:
        s.close()
    prod = B.BtSession(None, None, B.options({}), loopback=False, env={})
    prod.audit(types.SimpleNamespace(endpoint=("203.0.113.5", 51413), tracker_url="udp://tracker.example:1/a"))
    assert prod.addresses == {"203.0.113.5", "tracker.example"} and not prod.violations, "recorded, never refused"


def test_every_libtorrent_session_comes_from_the_factory():
    """No code but engines/bt_session.py calls ``<libtorrent>.session(...)`` (tests use the factory as well)."""
    bad = []
    for base in (ROOT / "cozone", ROOT / "tests"):
        for path in base.rglob("*.py"):
            if path.name == "bt_session.py" or "gui_scripts" in path.parts:
                continue
            tree = ast.parse(path.read_text("utf-8"))
            aliases = {a.asname or a.name for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))
                       for a in n.names if a.name == "libtorrent"}
            if not aliases and "libtorrent" not in path.read_text("utf-8"):
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "session" \
                        and not (isinstance(node.func.value, ast.Name) and node.func.value.id in ("self", "B")):
                    bad.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    assert not bad, bad


def test_the_app_adds_every_torrent_through_the_factory_session():
    """No code of the app but engines/bt_session.py calls ``add_torrent`` on a raw libtorrent session (``….ses``):
    every torrent goes through ``BtSession.add_torrent`` and its check."""
    bad = []
    for path in (ROOT / "cozone").rglob("*.py"):
        if path.name == "bt_session.py":
            continue
        for node in ast.walk(ast.parse(path.read_text("utf-8"))):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "add_torrent":
                recv = node.func.value
                name = recv.attr if isinstance(recv, ast.Attribute) else getattr(recv, "id", "")
                if name == "ses" or not name:
                    bad.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    assert not bad, bad
    assert "self.session.add_torrent(atp)" in (ROOT / "cozone" / "engines" / "bt_engine.py").read_text("utf-8")


@native_deps.requires_libtorrent
def test_what_a_normal_session_gets():
    import libtorrent as lt

    o = B.options({"up_kb": 1024, "down_kb": 0, "connections": 300, "encryption": "forced", "port": 0, "dht": True})
    pack = B.settings_for(lt, o, loopback=False)
    assert pack["listen_interfaces"] == "0.0.0.0:0" and pack["outgoing_interfaces"] == "", "IPv4, a random port"
    assert pack["rate_limit_ip_overhead"] is False, "the upload cap counts payload only"
    assert pack["ignore_limits_on_local_network"] is False, "the caps hold for peers on the local network too"
    assert pack["upload_rate_limit"] == 1024 * 1024 and pack["download_rate_limit"] == 0
    assert pack["proxy_type"] == lt.proxy_type_t.none and pack["force_proxy"] is False, "always direct"
    assert pack["out_enc_policy"] == pack["in_enc_policy"] == lt.enc_policy.pe_forced
    assert pack["connections_limit"] == 300 and pack["max_metadata_size"] == 10 * 1024 * 1024
    assert pack["enable_upnp"] is pack["enable_natpmp"] is False and pack["enable_dht"] is True
    assert pack["dht_bootstrap_nodes"] and "tracker" not in pack["dht_bootstrap_nodes"]
    assert pack["allow_multiple_connections_per_ip"] is False and pack["stop_tracker_timeout"] == 1
    assert pack["enable_outgoing_utp"] is False and "enable_incoming_utp" not in pack, "out over TCP, uTP taken in"
    assert B.settings_for(lt, B.options({"dht": False}), loopback=False)["dht_bootstrap_nodes"] == ""
    lo = B.settings_for(lt, B.options(BL.QUIET), loopback=True)
    assert lo["listen_interfaces"] == "127.0.0.1:0" and lo["outgoing_interfaces"] == "127.0.0.1"
    assert lo["allow_multiple_connections_per_ip"] is True
    assert B.options({"up_kb": -1, "encryption": "x", "connections": 9, "dht": "yes"}) == B.DEFAULTS
    assert B.settings_for(lt, B.options({}), False)["out_enc_policy"] == lt.enc_policy.pe_enabled, "允许, not forced"


def test_dht_nodes_only_never_the_node_id(fresh_appdata):
    entry = {b"dht state": {b"node-id": [b"\x01" * 20 + b"\x7f\x00\x00\x01"],
                            b"nodes": [bytes([203, 0, 113, 7, 0x1a, 0xe1]), bytes([198, 51, 100, 2, 0, 80]), b"junk"],
                            b"nodes6": [b"\x00" * 18]}}
    nodes = B.dht_nodes_of(entry)
    assert nodes == [("203.0.113.7", 6881), ("198.51.100.2", 80)]
    B.write_dht_nodes(nodes)
    raw = json.loads(TM.dht_nodes_path().read_text("utf-8"))
    assert raw == {"nodes": ["203.0.113.7:6881", "198.51.100.2:80"]} and "node" not in json.dumps(raw).replace(
        '"nodes"', "")
    assert not list(TM.dht_nodes_path().parent.glob("*.tmp")) and B.read_dht_nodes() == nodes

    class Ses:
        added: list = []

        def add_dht_node(self, ep):
            self.added.append(ep)

    for loopback, dht, want in ((False, True, nodes), (True, True, []), (False, False, [])):
        Ses.added = []
        s = B.BtSession(None, Ses(), B.options({"dht": dht}), loopback=loopback, env={})
        assert s.load_dht_nodes() == len(want) and Ses.added == want
    assert B.BtSession(None, Ses(), B.options({"dht": True}), loopback=True, env={}).save_dht_nodes() == 0
    TM.dht_nodes_path().write_text("{broken", "utf-8")
    assert B.read_dht_nodes() == []


@native_deps.requires_libtorrent
def test_the_bottleneck_hints():
    import libtorrent as lt

    w = lt.performance_warning_t
    s = B.BtSession(lt, None, B.options({"up_kb": 64, "connections": 100}), loopback=False, env={})
    assert s.hint() == ""
    s._perf(types.SimpleNamespace(warning_code=int(w.outstanding_disk_buffer_limit_reached)))
    assert s.hint() == B.HINT_DISK == "磁盘跟不上"
    s._hints.clear()
    s._perf(types.SimpleNamespace(warning_code=int(w.upload_limit_too_low)))
    assert s.hint() == "", "libtorrent's alert counts TCP overhead, which our cap leaves out"
    s.flag(B.HINT_NO_PEERS)
    s.flag(B.HINT_CONNECTIONS)
    assert s.hint() == "没有可用的节点", "no peers first"
    s._hints.clear()
    capped = types.SimpleNamespace(payload_down_speed=500_000, write_state=int(lt.peer_info.bw_limit), read_state=0)
    free = types.SimpleNamespace(payload_down_speed=400_000, write_state=0, read_state=0)

    class H:
        peers = [capped, capped, free]

        def get_peer_info(self):
            return self.peers

    def rates(got: int, capped: int, payload: int = 0, ip: float = 0.0274) -> types.SimpleNamespace:
        """A torrent's status figures as libtorrent books them: its TCP/IP overhead estimate (``ip`` of what moves)
        in both directions, plus the 13-byte header of every 16 KiB block received."""
        overhead = int(got * ip)
        return types.SimpleNamespace(num_connections=10, download_payload_rate=got,
                                     download_rate=int(got * (1 + 13 / 16384)) + overhead,
                                     upload_rate=overhead + capped, upload_payload_rate=payload)

    s.ses = object()
    s.check_peers(H(), rates(900_000, capped=62 * 1024, payload=50 * 1024))
    assert s.hint() == "上传限速太低拖慢下载"
    s._hints.clear()
    s.check_peers(H(), rates(3_000_000, capped=6 * 1024))
    assert s.hint() == "", "a fast download with nothing to upload: its TCP/IP overhead is no share of the cap"
    s.check_peers(H(), rates(900_000, capped=10 * 1024))
    assert s.hint() == "", "the cap is not even reached"
    st = rates(900_000, capped=10 * 1024)
    st.num_connections = 99
    s.check_peers(H(), st)
    assert s.hint() == "连接数到上限"
    s._hints.clear()
    H.peers = [types.SimpleNamespace(payload_down_speed=1, write_state=0, read_state=int(lt.peer_info.bw_disk))]
    st.num_connections = 1
    s.check_peers(H(), st)
    assert s.hint() == "磁盘跟不上"
