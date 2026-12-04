"""Resource metadata tests. Every application import runs in a six-env isolated child."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import textwrap

ROOT = Path(__file__).resolve().parents[1]


def run_isolated(tmp_path, source, timeout=45):
    env = dict(os.environ, OG_BT_LOOPBACK="1", QT_QPA_PLATFORM="offscreen", PYTHONDONTWRITEBYTECODE="1")
    for key in ("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP"):
        folder = tmp_path / key
        folder.mkdir(exist_ok=True)
        env[key] = str(folder)
    code = "import sys; sys.path.insert(0, " + repr(str(ROOT)) + ")\n" + textwrap.dedent(source)
    result = subprocess.run([sys.executable, "-I", "-B", "-c", code], cwd=tmp_path, env=env,
                            capture_output=True, text=True, encoding="utf-8", timeout=timeout)
    assert result.returncode == 0, result.stdout + "\n" + result.stderr
    return result.stdout


FIXTURE = '''
import hashlib
from pathlib import Path
from cozone.core import torrent_meta as TM
from cozone.core import resource_bt as RB

def fixture(version="v1", size=49152):
    # Genuine hand-written BEP3 piece hashes and BEP52 SHA256 Merkle tree.
    blob = bytes((i * 17 + 31) % 251 for i in range(size))
    piece = 16384
    chunks = [blob[i:i+piece] for i in range(0, len(blob), piece)]
    layer = [hashlib.sha256(c).digest() for c in chunks]
    nodes = layer + [bytes(32)] * ((1 << (len(layer)-1).bit_length()) - len(layer))
    while len(nodes) > 1:
        nodes = [hashlib.sha256(nodes[i] + nodes[i+1]).digest() for i in range(0, len(nodes), 2)]
    info = {b"name": b"fixture.bin", b"piece length": piece}
    root = {b"info": info}
    if version in ("v1", "hybrid"):
        info.update({b"length": len(blob), b"pieces": b"".join(hashlib.sha1(c).digest() for c in chunks)})
    if version in ("v2", "hybrid"):
        info.update({b"meta version": 2, b"file tree": {b"fixture.bin": {b"": {
            b"length": len(blob), b"pieces root": nodes[0]}}}})
        if len(blob) > piece:
            root[b"piece layers"] = {nodes[0]: b"".join(layer)}
    return blob, TM.bencode(root)
'''


def test_cache_authentication_and_create_only_export(tmp_path):
    run_isolated(tmp_path, FIXTURE + '''
from cozone.engines import bt_storage
blob, data = fixture()
magnet = TM.store_torrent(data)
dest = Path("export.torrent")
r = RB.probe_metadata(magnet, dest)
assert r["ok"] and r["source"] == "cache" and r["export_complete"], r
assert r["download_payload"] == r["upload_payload"] == 0
assert dest.read_bytes() == data
assert r["total"] == len(blob) and r["files"][0]["path"] == "fixture.bin"
assert not RB.probe_metadata(magnet, dest)["ok"]  # never overwrite
assert dest.read_bytes() == data
ident = TM.read_torrent(data).ident
TM.torrent_path(ident).write_bytes(fixture(size=32768)[1])
r = RB.probe_metadata(magnet)
assert not r["ok"] and "哈希" in r["error"], r
''')


def test_v2_hybrid_complete_layers_and_missing_layers(tmp_path):
    run_isolated(tmp_path, FIXTURE + '''
for version in ("v2", "hybrid"):
    blob, data = fixture(version)
    info = TM.read_torrent(data)
    assert RB._export_integrity(data, info) == (True, []), version
    magnet = TM.store_torrent(data)
    r = RB.probe_metadata(magnet, Path(version + ".torrent"))
    assert r["ok"] and r["export_complete"] and r["version"] == version, r
    raw = TM.bdecode(data)
    raw.pop(b"piece layers")
    TM.store_torrent(TM.bencode(raw))
    r = RB.probe_metadata(magnet)
    assert r["ok"] and not r["export_complete"] and r["warnings"], r
    dest = Path(version + "-bad.torrent")
    r = RB.probe_metadata(magnet, dest)
    assert not r["ok"] and r["status"] == "incomplete" and not dest.exists(), r
    raw[b"piece layers"] = {b"x"*32: b"y"*96}
    assert not RB._export_integrity(TM.bencode(raw), info)[0]
# Single-piece v2 needs no piece layer and can be exported in full.
blob, data = fixture("v2", 12345)
assert RB.probe_metadata(TM.store_torrent(data), "small-v2.torrent")["export_complete"]
''')


def test_validation_deadline_cancel_and_loopback_guard(tmp_path):
    run_isolated(tmp_path, FIXTURE + '''
import threading, time
from unittest.mock import patch
bad = "magnet:?xt=urn:btih:" + "a"*40
with patch.object(RB.subprocess, "Popen", side_effect=AssertionError("must not spawn")):
    assert not RB.probe_metadata("magnet:?")["ok"]
    assert not RB.probe_metadata(bad + "x"*65536)["ok"]
    assert RB.probe_metadata(bad, deadline=time.monotonic()-1)["status"] == "timeout"
    assert RB.probe_metadata(bad, deadline=float("nan"))["status"] == "error"
    stop = threading.Event(); stop.set()
    assert RB.probe_metadata(bad, stop=stop)["status"] == "cancelled"
    r = RB.probe_metadata(bad + "&tr=http://example.com/announce")
    assert not r["ok"] and "127.0.0.1" in r["error"], r
    assert not RB.probe_metadata(bad, peers=["8.8.8.8:1234"])["ok"]
    assert not RB.probe_metadata(bad, peers=["localhost:1234"])["ok"]
''')


def test_owned_worker_timeout_and_slow_spawn_cancel_reap(tmp_path):
    run_isolated(tmp_path, FIXTURE + '''
import sys, threading, time
from unittest.mock import patch
real = RB.subprocess.Popen
owned = []
def launch(*args, **kwargs):
    proc = real(*args, **kwargs)
    owned.append(proc)
    return proc
command = ([sys.executable, "-I", "-c", "import sys,time; sys.stdin.buffer.read(); time.sleep(60)"], None)
with patch.object(RB, "_command", return_value=command), patch.object(RB.subprocess, "Popen", side_effect=launch):
    r = RB._exchange({}, None, time.monotonic()+.3)
    assert r["status"] == "timeout", r
assert owned[0].returncode is not None
assert owned[0].stdin.closed and owned[0].stdout.closed
stop = threading.Event()
def slow(*args, **kwargs):
    time.sleep(.2)
    return launch(*args, **kwargs)
threading.Timer(.05, stop.set).start()
with patch.object(RB, "_command", return_value=command), patch.object(RB.subprocess, "Popen", side_effect=slow):
    r = RB._exchange({}, stop, time.monotonic()+2)
    assert r["status"] == "cancelled", r
assert all(p.returncode is not None and p.stdin.closed and p.stdout.closed for p in owned)
''')


def test_actual_loopback_metadata_zero_payload_and_export_integrity(tmp_path):
    run_isolated(tmp_path, FIXTURE + '''
import time
from tests.bt_local import Seeder, assert_loopback
import libtorrent as lt
for version, size in (("v1",49152),("v2",49152),("hybrid",49152),("v2",12345)):
    blob, data = fixture(version, size)
    # The real binding must accept the hand-built metainfo and piece layers.
    ti = lt.torrent_info(lt.bdecode(data))
    save = Path(version + str(size)); save.mkdir()
    (save / "fixture.bin").write_bytes(blob)
    seeder = Seeder(data, save)
    try:
        info = TM.read_torrent(data)
        magnet = TM.magnet_uri(info)
        dest = Path(version + str(size) + ".torrent")
        r = RB.probe_metadata(magnet, stop=None, deadline=time.monotonic()+15, peers=[seeder.peer])
        assert r["ok"], (version, size, r)
        assert r["source"] == "network" and r["version"] == version
        assert r["download_payload"] == r["upload_payload"] == 0
        assert r["evidence"]["payload_files"] == 0 and r["evidence"]["upload_mode"]
        assert not r["evidence"]["violations"]
        assert set(r["evidence"]["addresses"]) <= {"127.0.0.1"}
        # The independent serving session must also report no payload sent.
        assert seeder.handle.status().total_payload_upload == 0
        assert seeder.handle.status().total_payload_download == 0
        exported = RB.probe_metadata(magnet, dest)
        if version != "v1" and size > 16384:
            assert not r["export_complete"] and not exported["ok"] and not dest.exists(), exported
        else:
            assert r["export_complete"] and exported["ok"]
            assert TM.read_torrent(dest).ident == info.ident
        assert_loopback(seeder.session)
    finally:
        seeder.close()
''', timeout=85)
