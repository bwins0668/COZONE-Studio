"""Offline regression & feature tests for Worker 4:
Netdisk engines, archive unpack & password vault, share probe/extract, and Capture/Transfers/Picker Studio UI.
"""
from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import hashlib
import hmac
import os
from pathlib import Path
import socket
import struct
import threading
import time
import zipfile
import zlib

import pytest

from cozone.core import archive_extract as AE
from cozone.core import automation_rules as AR
from cozone.core import bt_source_health as BTH
from cozone.core import netdisk_preview as NP
from cozone.core import netdisk_search_models as NSM
from cozone.core import share_extract as SE
from cozone.core import share_probe as SP
from cozone.core.models import TaskOptions, TaskSpec
from cozone.engines import netdisk as ND
from cozone.engines.ctfile import CtFileResolver, _strip_html
from cozone.engines.quark import QuarkFamilyResolver, quark as quark_config


# ---------------------------------------------------------------------------
# 1. Archive Extraction & Password Vault
# ---------------------------------------------------------------------------


def _make_plain_zip(path: Path, files: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return path


def _make_zipcrypto_entry(name: str, payload: bytes, password: str) -> bytes:
    """Create a valid ZipCrypto-encrypted single-member ZIP archive in pure Python."""
    crc = zlib.crc32(payload) & 0xFFFFFFFF
    comp = zlib.compress(payload)[2:-4]  # raw deflate stream

    def _crc32_byte(c: int, b: int) -> int:
        return zlib.crc32(bytes([b]), c ^ 0xFFFFFFFF) ^ 0xFFFFFFFF

    keys = [0x12345678, 0x23456789, 0x34567890]

    def _update(b: int) -> None:
        keys[0] = _crc32_byte(keys[0], b)
        keys[1] = ((keys[1] + (keys[0] & 0xFF)) * 134775813 + 1) & 0xFFFFFFFF
        keys[2] = _crc32_byte(keys[2], (keys[1] >> 24) & 0xFF)

    def _stream_byte() -> int:
        t = (keys[2] | 2) & 0xFFFF
        return ((t * (t ^ 1)) >> 8) & 0xFF

    for ch in password.encode("utf-8"):
        _update(ch)

    # 12-byte ZipCrypto encryption header; byte 11 is high byte of CRC32
    header = bytes([1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, (crc >> 24) & 0xFF])
    enc = bytearray()
    for b in header + comp:
        k = _stream_byte()
        _update(b)
        enc.append(b ^ k)

    name_b = name.encode("utf-8")
    flags = 0x0001 | 0x0800  # encrypted + UTF-8
    method = 8  # deflate
    local = struct.pack(
        "<IHHHHHIIIHH",
        0x04034B50,
        20,
        flags,
        method,
        0,
        0,
        crc,
        len(enc),
        len(payload),
        len(name_b),
        0,
    ) + name_b + bytes(enc)
    cd_offset = len(local)
    central = struct.pack(
        "<IHHHHHHIIIHHHHHII",
        0x02014B50,
        20,
        20,
        flags,
        method,
        0,
        0,
        crc,
        len(enc),
        len(payload),
        len(name_b),
        0,
        0,
        0,
        0,
        0,
        0,
    ) + name_b
    eocd = struct.pack(
        "<IHHHHIIH",
        0x06054B50,
        0,
        0,
        1,
        1,
        len(central),
        cd_offset,
        0,
    )
    return local + central + eocd


def test_zipcrypto_check_byte_collision_retries_remaining_candidates(tmp_path: Path, monkeypatch) -> None:
    arc = tmp_path / "secret.zip"
    arc.write_bytes(_make_zipcrypto_entry("hello.txt", b"super secret content " * 50, "real_pw_42"))

    orig_open = zipfile.ZipFile.open
    collided = {"once": False}

    class _CollidingStream:
        def read(self, _n=-1):
            raise zlib.error("Error -3 while decompressing data: invalid block type")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def _patched_open(self, name, mode="r", pwd=None, **kw):
        if pwd == b"collide_pw" and not collided["once"]:
            collided["once"] = True
            return _CollidingStream()
        return orig_open(self, name, mode=mode, pwd=pwd, **kw)

    monkeypatch.setattr(zipfile.ZipFile, "open", _patched_open)
    dest, count, used = AE.extract_archive_with_passwords(arc, passwords=["collide_pw", "real_pw_42"])
    assert count == 1
    assert used == "real_pw_42"
    assert (dest / "hello.txt").read_bytes() == b"super secret content " * 50


def test_partial_extract_rollback_cleans_unencrypted_files_on_failure(tmp_path: Path, monkeypatch) -> None:
    arc = tmp_path / "hybrid.zip"
    _make_plain_zip(arc, {"plain_first.txt": b"unencrypted", "second.txt": b"will_fail"})

    orig_infolist = zipfile.ZipFile.infolist
    orig_open = zipfile.ZipFile.open

    def _patched_infolist(self):
        infos = orig_infolist(self)
        for inf in infos:
            if inf.filename == "second.txt":
                inf.flag_bits |= 0x1  # mark member 2 encrypted
        return infos

    def _fail_second(self, info, mode="r", pwd=None, **kw):
        nm = info.filename if isinstance(info, zipfile.ZipInfo) else str(info)
        if nm == "second.txt":
            raise RuntimeError("Bad password for file 'second.txt'")
        return orig_open(self, info, mode=mode, pwd=pwd, **kw)

    monkeypatch.setattr(zipfile.ZipFile, "infolist", _patched_infolist)
    monkeypatch.setattr(zipfile.ZipFile, "open", _fail_second)

    dest = tmp_path / "hybrid_out"
    with pytest.raises(ValueError, match="密码"):
        AE.extract_zip_safely(arc, dest, password="wrong")
    assert not (dest / "plain_first.txt").exists()
    assert not dest.exists()


def test_winzip_aes_hmac_failure_distinguished_from_wrong_password(tmp_path: Path) -> None:
    # Build a raw WinZip AES-256 ZIP entry whose 2-byte pwd_verify matches "goodpw" but 10-byte HMAC is corrupted
    salt = b"\x11" * 16
    dk = hashlib.pbkdf2_hmac("sha1", b"goodpw", salt, 1000, dklen=32 + 32 + 2)
    pwd_verify = dk[64:66]
    ciphertext = b"\xaa" * 16
    bad_mac = b"\x00" * 10
    if hmac.compare_digest(bad_mac, hmac.new(dk[32:64], ciphertext, hashlib.sha1).digest()[:10]):
        bad_mac = b"\xff" * 10
    aes_body = salt + pwd_verify + ciphertext + bad_mac

    # WinZip AES extra field (0x9901): version=2, vendor='AE', strength=3 (AES-256), actual_method=0 (STORE)
    extra = struct.pack("<HHHB2sBH", 0x9901, 7, 2, 0x41, b"E", 3, 0)
    # Fix extra layout: header_id(2), data_size(2), version(2), vendor(2 bytes b'AE'), strength(1), method(2)
    extra = struct.pack("<HHH2sBH", 0x9901, 7, 2, b"AE", 3, 0)
    name_b = b"corrupt.bin"
    local = struct.pack(
        "<IHHHHHIIIHH",
        0x04034B50,
        51,
        0x0001,
        99,
        0,
        0,
        0,
        len(aes_body),
        len(ciphertext),
        len(name_b),
        len(extra),
    ) + name_b + extra + aes_body
    cd_off = len(local)
    central = struct.pack(
        "<IHHHHHHIIIHHHHHII",
        0x02014B50,
        51,
        51,
        0x0001,
        99,
        0,
        0,
        0,
        len(aes_body),
        len(ciphertext),
        len(name_b),
        len(extra),
        0,
        0,
        0,
        0,
        0,
    ) + name_b + extra
    eocd = struct.pack("<IHHHHIIH", 0x06054B50, 0, 0, 1, 1, len(central), cd_off, 0)
    arc = tmp_path / "aes_bad_mac.zip"
    arc.write_bytes(local + central + eocd)

    with pytest.raises(ValueError, match="AES HMAC 校验失败"):
        AE.extract_zip_safely(arc, tmp_path / "out_aes", password="goodpw")


def test_7z_bomb_cap_separator_parsing_and_non_interactive_p_flag(tmp_path: Path, monkeypatch) -> None:
    arc = tmp_path / "pkg.7z"
    arc.write_bytes(b"7z\xbc\xaf\x27\x1c" + b"\x00" * 32)
    stub = tmp_path / "7z.exe"
    stub.write_text("", encoding="utf-8")

    calls: list[tuple[list[str], dict]] = []

    class _Proc:
        def __init__(self, returncode: int, stdout: str = "", stderr: str = ""):
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    # Case 1: header Path before '----------' has '..' (must be ignored), member Size exceeds max_total_bytes -> bomb error
    def _fake_run_bomb(cmd, **kw):
        calls.append((list(cmd), dict(kw)))
        out = (
            "Path = ../outside/pkg.7z\n"
            "Type = 7z\n"
            "----------\n"
            "Path = huge.bin\n"
            "Size = 5000000000\n"
        )
        return _Proc(0, stdout=out)

    monkeypatch.setattr(AE.subprocess, "run", _fake_run_bomb)
    with pytest.raises(ValueError, match="安全上限"):
        AE.extract_archive_safely(arc, tmp_path / "out_bomb", seven_zip=str(stub))
    assert calls
    cmd0, kw0 = calls[0]
    assert "-p" in cmd0  # non-interactive even with empty password
    assert kw0.get("stdin") == AE.subprocess.DEVNULL

    # Case 2: safe listing succeeds and extracts
    calls.clear()

    def _fake_run_ok(cmd, **kw):
        calls.append((list(cmd), dict(kw)))
        if "l" in cmd:
            out = (
                "Path = ../header_ignored.7z\n"
                "----------\n"
                "Path = dir/ok.txt\n"
                "Size = 128\n"
            )
            return _Proc(0, stdout=out)
        # Simulate extraction into -o<dest>
        o_arg = next(a[2:] for a in cmd if a.startswith("-o"))
        out_f = Path(o_arg) / "dir" / "ok.txt"
        out_f.parent.mkdir(parents=True, exist_ok=True)
        out_f.write_text("extracted", encoding="utf-8")
        return _Proc(0, stdout="Everything is Ok\n")

    monkeypatch.setattr(AE.subprocess, "run", _fake_run_ok)
    dest, cnt = AE.extract_archive_safely(arc, tmp_path / "out_ok", password="", seven_zip=str(stub))
    assert cnt == 1
    assert (dest / "dir" / "ok.txt").read_text(encoding="utf-8") == "extracted"
    assert all(kw.get("stdin") == AE.subprocess.DEVNULL for _c, kw in calls)
    assert any(a == "-p" for a in calls[-1][0])


def test_bsdtar_fast_fail_on_encrypted_and_split_7z(tmp_path: Path, monkeypatch) -> None:
    v1 = tmp_path / "movie.7z.001"
    v2 = tmp_path / "movie.7z.002"
    v1.write_bytes(b"7z" + b"\x00" * 16)
    v2.write_bytes(b"\x00" * 16)
    monkeypatch.setattr(AE, "detect_7z_binary", lambda: None)
    monkeypatch.setattr(AE, "detect_bsdtar_binary", lambda: "tar.exe")

    run_count = {"n": 0}

    def _should_not_spawn(*_a, **_kw):
        run_count["n"] += 1
        raise AssertionError("bsdtar must not spawn for split .7z volumes")

    monkeypatch.setattr(AE.subprocess, "run", _should_not_spawn)
    with pytest.raises(ValueError, match="7-Zip"):
        AE.extract_archive_with_passwords(v1, passwords=["p1", "p2", "p3", "p4"])
    assert run_count["n"] == 0

    # Direct passworded .7z spawns 0 processes
    enc7 = tmp_path / "enc.7z"
    enc7.write_bytes(b"7z" + b"\x00" * 16)
    with pytest.raises(ValueError, match="7-Zip"):
        AE.extract_archive_safely(enc7, password="pw1")
    assert run_count["n"] == 0

    # Password list against encrypted .7z probes at most once via bsdtar and stops immediately (never 32 doomed spawns)
    class _EncProc:
        returncode = 1
        stdout = ""
        stderr = "tar: Passphrase required for this entry"

    probe_calls = {"n": 0}

    def _fake_enc_tar(*_a, **_kw):
        probe_calls["n"] += 1
        return _EncProc()

    monkeypatch.setattr(AE.subprocess, "run", _fake_enc_tar)
    with pytest.raises(ValueError, match="7-Zip"):
        AE.extract_archive_with_passwords(enc7, passwords=[f"pw{i}" for i in range(32)])
    assert probe_calls["n"] == 1


def test_split_volume_detection_part00_r00_default_dir_and_is_file_filter(tmp_path: Path) -> None:
    # default_extract_dir strips split suffixes cleanly (never creates a folder named foo.7z!)
    assert AE.default_extract_dir(tmp_path / "foo.7z.001") == tmp_path / "foo"
    assert AE.default_extract_dir(tmp_path / "foo.part1.rar") == tmp_path / "foo"
    assert AE.default_extract_dir(tmp_path / "foo.part00.rar") == tmp_path / "foo"
    assert AE.default_extract_dir(tmp_path / "bar.zip") == tmp_path / "bar"

    # 0-indexed .part00.rar + .part01.rar
    d0 = tmp_path / "zero_idx"
    d0.mkdir()
    (d0 / "pack.part00.rar").write_bytes(b"a")
    (d0 / "pack.part01.rar").write_bytes(b"b")
    g0 = AE.detect_split_archive_group(d0 / "pack.part01.rar")
    assert g0 is not None
    assert g0.entry_volume.name == "pack.part00.rar"
    assert g0.missing_volumes == ()

    # Legacy .rar + .r00 + .r01
    d1 = tmp_path / "old_rar"
    d1.mkdir()
    (d1 / "legacy.rar").write_bytes(b"a")
    (d1 / "legacy.r00").write_bytes(b"b")
    (d1 / "legacy.r02").write_bytes(b"c")
    g1 = AE.detect_split_archive_group(d1 / "legacy.r00")
    assert g1 is not None
    assert g1.entry_volume.name == "legacy.rar"
    assert "legacy.r01" in g1.missing_volumes

    # find_extractable_archive must ignore directories named foo.zip
    d2 = tmp_path / "dir_trap"
    d2.mkdir()
    (d2 / "trap.zip").mkdir()
    assert AE.find_extractable_archive(d2, "trap.zip") is None


def test_collect_candidate_passwords_decodes_gb18030_sidecar(tmp_path: Path) -> None:
    note = tmp_path / "说明.txt"
    note.write_bytes("解压密码：中文密码888\n".encode("gb18030"))
    cands = AE.collect_candidate_passwords(tmp_path)
    assert "中文密码888" in cands


def test_password_vault_cross_platform_fallback_lock_and_timestamped_bad(tmp_path: Path) -> None:
    vault = AR.PasswordVaultStore(tmp_path)
    assert vault.remember("task_pw", task_id="t1")
    assert vault.remember("plat_lanzou_pw", platform="lanzou")
    assert vault.remember("other_task_pw", task_id="t_other")
    assert vault.remember("global_pw")

    # Default scoped call remains backwards compatible with test_studio80_p8_automation
    strict = vault.candidates_for(task_id="t1", folder=str(tmp_path / "f1"), platform="quark")
    assert strict[:2] == ["task_pw", "global_pw"]
    assert "plat_lanzou_pw" not in strict

    # With include_fallbacks=True, cross-platform & other entries rank below matches as fallbacks
    with_fb = vault.candidates_for(task_id="t1", folder=str(tmp_path / "f1"), platform="quark", include_fallbacks=True)
    assert with_fb.index("task_pw") < with_fb.index("global_pw")
    assert with_fb.index("global_pw") < with_fb.index("plat_lanzou_pw")
    assert with_fb.index("plat_lanzou_pw") < with_fb.index("other_task_pw")

    # Concurrent remembers are thread-safe under RLock
    def _add(i: int) -> bool:
        return vault.remember(f"thr_pw_{i}", platform="quark")

    with ThreadPoolExecutor(max_workers=6) as pool:
        assert all(pool.map(_add, range(12)))
    assert len(vault.load()) >= 12

    # Corrupt store twice: prior .bad is NEVER overwritten; timestamped .bad-* is created
    vault.path.write_text("{corrupt_first", encoding="utf-8")
    with pytest.raises(AR.VaultError):
        vault.load()
    assert vault.backup_path.read_text(encoding="utf-8") == "{corrupt_first"

    vault.path.write_text("{corrupt_second", encoding="utf-8")
    with pytest.raises(AR.VaultError):
        vault.load()
    assert vault.backup_path.read_text(encoding="utf-8") == "{corrupt_first"
    stamped = [p for p in tmp_path.glob("password_vault.json.bad-*") if p.is_file()]
    assert stamped and stamped[0].read_text(encoding="utf-8") == "{corrupt_second"


def test_webhook_blocks_userinfo_and_categorize_move_blocks_reparse(tmp_path: Path, monkeypatch) -> None:
    with pytest.raises(ValueError, match="用户名或密码"):
        AR._validate_webhook_url("http://admin:secret@127.0.0.1:8080/hook")

    sample = tmp_path / "clip.mp4"
    sample.write_bytes(b"video")
    engine = AR.AutomationRuleEngine(base_dir=tmp_path)
    rule = AR.AutomationRule(id="r1", name="cat", actions=("categorize_move",))
    ctx = AR.TaskAutomationContext(task_id="t1", platform="lanzou", title="clip.mp4", url="https://example.com", folder=str(tmp_path), file_path=str(sample))

    monkeypatch.setattr(AR, "_is_reparse_or_symlink", lambda p: Path(p) == sample)
    rep = engine.execute_task_done(ctx, rules=[rule])
    assert rep.results[0].status == "error"
    assert sample.exists()


# ---------------------------------------------------------------------------
# 2. Netdisk Engines, Share Probe, Share Extract, Models & BT Health
# ---------------------------------------------------------------------------


def test_text_pwd_never_matches_archive_unpack_passwords() -> None:
    for sample in (
        "解压缩密码：9999",
        "压缩密码：8888",
        "压缩包密码：7777",
        "解压密码: 6666",
        "unpack_pwd=abcd",
        "unzip_pwd: efgh",
        "archive_pwd=ijkl",
        "unpack-pwd=mnop",
        "unzip pwd: qrst",
    ):
        assert ND.text_pwd(sample) == "", f"false match on {sample!r}"
    assert ND.text_pwd("解压缩密码：9999 提取码：ab12") == "ab12"
    assert ND.text_unpack_pwd("压缩包密码：7777") == "7777"


def test_rel_dir_tree_preservation_cycle_guard_and_traversal_defense(tmp_path: Path) -> None:
    @dataclass
    class _Ctrl:
        def check(self):
            return None

    @dataclass
    class _Em:
        control: _Ctrl = field(default_factory=_Ctrl)
        logs: list[str] = field(default_factory=list)

        def log(self, msg: str):
            self.logs.append(msg)

    class _CyclicResolver:
        def __init__(self):
            self.calls: list[str] = []

        def open_session(self, url, pwd=""):
            return ND.NetdiskSession(platform="quark", share_id="S1", title="合集", root_id="root")

        def list(self, session, dir_id=""):
            self.calls.append(dir_id)
            if dir_id == "root":
                return [ND.NetdiskFile(fid="d1", name="Season 1", is_dir=True)]
            if dir_id == "d1":
                return [
                    ND.NetdiskFile(fid="d2", name="Bonus", is_dir=True),
                    ND.NetdiskFile(fid="d1", name="LoopSelf", is_dir=True),  # cycle!
                    ND.NetdiskFile(fid="f1", name="ep01.mkv", size=100),
                ]
            if dir_id == "d2":
                return [
                    ND.NetdiskFile(fid="root", name="LoopRoot", is_dir=True),  # cycle to root!
                    ND.NetdiskFile(fid="f2", name="making.mp4", size=50),
                ]
            return []

    res = _CyclicResolver()
    sess = res.open_session("https://pan.quark.cn/s/abc")
    files = ND.collect_netdisk_files(res, sess, _Em())
    by_fid = {f.fid: f for f in files}
    assert by_fid["f1"].rel_dir == "Season 1"
    assert by_fid["f2"].rel_dir == "Season 1/Bonus"
    assert res.calls.count("d1") == 1
    assert res.calls.count("d2") == 1

    # Preview preserves rel_dir and breaks cycles too
    prev = NP.list_share_files("https://pan.quark.cn/s/abc", resolver_factory=lambda _p, _u, _h: _CyclicResolver())
    assert {f.fid: f.rel_dir for f in prev.files} == {"f1": "Season 1", "f2": "Season 1/Bonus"}

    # Target path preserves subfolders & neutralizes traversal
    base = tmp_path / "share"
    base.mkdir()
    ok_path = ND.netdisk_target_path(base, by_fid["f2"], create_parent=True)
    assert ok_path == base / "Season 1" / "Bonus" / "making.mp4"
    assert ok_path.parent.is_dir()

    evil = ND.NetdiskFile(fid="fx", name="x.txt", rel_dir="../../escape/..\\evil")
    safe_p = ND.netdisk_target_path(base, evil)
    assert safe_p.resolve().is_relative_to(base.resolve())
    assert ".." not in safe_p.parts


def test_mirrors_failover_and_pool_drain_before_cleanup_and_persist(tmp_path: Path, monkeypatch) -> None:
    # 1. link_refresher returns mirror list when mirrors present, bare str otherwise
    class _R:
        def __init__(self, mirrors):
            self._mirrors = mirrors

        def download_link(self, _s, _f):
            return ND.NetdiskLink(url="https://cdn1/file", mirrors=self._mirrors)

    f0 = ND.NetdiskFile(fid="1", name="a.bin")
    s0 = ND.NetdiskSession(platform="baidu", share_id="S")
    assert ND.link_refresher(_R(("https://cdn1/file", "https://cdn2/file")), s0, f0)() == [
        "https://cdn1/file",
        "https://cdn2/file",
    ]
    assert ND.link_refresher(_R(()), s0, f0)() == "https://cdn1/file"

    # 2. QuarkFamilyResolver copies proxies to _guest and close() closes _guest
    import requests

    api_sess = requests.Session()
    api_sess.proxies = {"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"}
    qr = QuarkFamilyResolver(ND.NetdiskHttp(api_sess), quark_config())
    assert qr._guest.proxies == api_sess.proxies
    closed = {"flag": False}
    orig_close = qr._guest.close

    def _track_close():
        closed["flag"] = True
        orig_close()

    qr._guest.close = _track_close  # type: ignore[method-assign]
    qr.close()
    assert closed["flag"] is True
    api_sess.close()

    # 3. AliyunEngine drains downloader BEFORE _persist_tokens & resolver.cleanup even on exception
    from cozone.engines import aliyun as aliyun_mod
    from cozone.engines import aliyun_engine as AE_MOD

    events: list[str] = []

    class _FakeAliResolver:
        def __init__(self, _http, access_token="", refresh_token=""):
            self.access_token = "new_acc"
            self.refresh_token = "new_ref"

        def open_session(self, _u, _p=""):
            return ND.NetdiskSession(platform="aliyun", share_id="S", title="Demo", root_id="root")

        def list(self, _s, _d=""):
            return [
                ND.NetdiskFile(fid="1", name="a.bin"),
                ND.NetdiskFile(fid="2", name="b.bin"),
            ]

        def download_link(self, _s, file):
            if file.fid == "2":
                raise RuntimeError("boom on file 2")
            return ND.NetdiskLink(url="https://cdn/a", cleanup="tok1")

        def cleanup(self, tok):
            events.append(f"cleanup:{tok}")

    class _FakePool:
        def shutdown(self, wait=True, cancel_futures=False):
            events.append(f"drain:{wait}:{cancel_futures}")

    class _FakeDL:
        def __init__(self):
            self.pool = _FakePool()

        def add(self, url, *_a, **_kw):
            events.append(f"add:{url}")

        def wait(self):
            events.append("wait")

    monkeypatch.setattr(aliyun_mod, "AliyunResolver", _FakeAliResolver)
    monkeypatch.setattr(AE_MOD, "make_netdisk_downloader", lambda *_a, **_kw: _FakeDL())
    monkeypatch.setattr(AE_MOD, "read_login_meta", lambda _p: {"access_token": "old_acc", "refresh_token": "old_ref"})
    monkeypatch.setattr(AE_MOD, "write_login_meta", lambda _p, **kw: events.append(f"persist:{sorted(kw.keys())}"))

    @dataclass
    class _Ctrl2:
        def check(self):
            return None

    @dataclass
    class _Em2:
        control: _Ctrl2 = field(default_factory=_Ctrl2)
        fail: int = 0

        def log(self, _m):
            pass

    spec = TaskSpec(url="https://www.alipan.com/s/abcdef", platform="aliyun", kind="single", out_dir=str(tmp_path), options=TaskOptions(timeout=5))
    with pytest.raises(RuntimeError, match="boom on file 2"):
        AE_MOD.AliyunEngine().run(spec, _Em2())
    assert events.index("drain:True:True") < events.index("persist:['access_token', 'refresh_token']")
    assert events.index("drain:True:True") < events.index("cleanup:tok1")


def test_ctfile_html_unescape_bad_code_and_top_level_subdir_url() -> None:
    assert _strip_html("<a href='/f/1'>Rock &amp; Roll &lt;FLAC&gt;.zip</a>") == "Rock & Roll <FLAC>.zip"

    class _FakeHttp:
        def __init__(self, responses):
            self._responses = list(responses)

        def get(self, url, **_kw):
            return self._responses.pop(0)

    # Non-numeric code raises TransientError instead of crashing ValueError
    bad_res = ND.HttpResult(200, {}, b'{"code": "ERR_BAD", "message": "oops"}', "https://webapi.ctfile.com/getfile.php")
    r_bad = CtFileResolver(_FakeHttp([bad_res]))
    with pytest.raises(ND.TransientError, match="oops"):
        r_bad.open_session("https://url00.ctfile.com/f/12345-6789")

    # Top-level url in subfolder _fetch_dir_meta works
    sub_meta = ND.HttpResult(200, {}, b'{"code": 200, "url": "/getdir_list.php?sub=1"}', "https://webapi.ctfile.com/getdir.php")
    sub_tbl = ND.HttpResult(
        200,
        {},
        b'{"aaData": [["", "<a href=\\"/f/abc123\\">A &amp; B.zip</a>", "1.5 MB"]]}',
        "https://webapi.ctfile.com/getdir_list.php?sub=1",
    )
    r_sub = CtFileResolver(_FakeHttp([sub_meta, sub_tbl]))
    sess = ND.NetdiskSession(platform="ctfile", share_id="D1", title="Dir", state={"kind": "d", "origin": "https://url00.ctfile.com"})
    items = r_sub.list(sess, "99")
    assert len(items) == 1
    assert items[0].name == "A & B.zip"


def test_share_extract_base64_ed2k_flashget_qqdl_and_line_position() -> None:
    ed2k_url = "ed2k://|file|Movie.mkv|123456|0123456789ABCDEF0123456789ABCDEF|/"
    b64_ed2k = base64.b64encode(ed2k_url.encode("utf-8")).decode("ascii")
    fg_raw = "flashget://" + base64.b64encode(b"[FLASHGET]https://pan.baidu.com/s/1fgtest[FLASHGET]").decode("ascii")
    b64_fg = base64.b64encode(fg_raw.encode("utf-8")).decode("ascii")
    qq_raw = "qqdl://" + base64.b64encode(b"https://pan.quark.cn/s/qqtest123").decode("ascii")
    b64_qq = base64.b64encode(qq_raw.encode("utf-8")).decode("ascii")

    recs = SE.extract_share_records(f"{b64_ed2k}\n{b64_fg} 提取码: 1234\n{b64_qq} 提取码: 5678")
    urls = [r.url for r in recs]
    assert ed2k_url in urls
    assert "https://pan.baidu.com/s/1fgtest" in urls
    assert "https://pan.quark.cn/s/qqtest123" in urls
    by_u = {r.url: r for r in recs}
    assert by_u["https://pan.baidu.com/s/1fgtest"].access_code == "1234"
    assert by_u["https://pan.quark.cn/s/qqtest123"].access_code == "5678"

    # Special thunder link with trailing punctuation preserves exact line_no and per-line code
    th1 = "thunder://" + base64.b64encode(b"AAhttps://pan.baidu.com/s/1aaaZZ").decode("ascii")
    th2 = "thunder://" + base64.b64encode(b"AAhttps://pan.quark.cn/s/bbbZZ").decode("ascii")
    recs2 = SE.extract_share_records(f"{th1} 提取码: aa11\n{th2} 提取码: bb22")
    assert len(recs2) == 2
    assert recs2[0].line_no == 1 and recs2[0].access_code == "aa11"
    assert recs2[1].line_no == 2 and recs2[1].access_code == "bb22"


def test_canonical_netdisk_key_preserves_query_and_fragment_ids() -> None:
    k_bd1 = NSM.canonical_netdisk_key("baidu", "https://pan.baidu.com/share/init?surl=AAA&pwd=1111")
    k_bd2 = NSM.canonical_netdisk_key("baidu", "https://pan.baidu.com/share/init?surl=BBB&pwd=1111")
    k_bd1_pwd2 = NSM.canonical_netdisk_key("baidu", "https://pan.baidu.com/share/init?surl=AAA&pwd=9999")
    assert k_bd1 != k_bd2
    assert k_bd1 == k_bd1_pwd2

    k_139_a = NSM.canonical_netdisk_key("cloud139", "https://yun.139.com/shareweb/#/w/i/2qAAA")
    k_139_b = NSM.canonical_netdisk_key("cloud139", "https://yun.139.com/shareweb/#/w/i/2qBBB")
    assert k_139_a != k_139_b

    k_gd_a = NSM.canonical_netdisk_key("gdrive", "https://drive.google.com/open?id=1AAA")
    k_gd_b = NSM.canonical_netdisk_key("gdrive", "https://drive.google.com/open?id=1BBB")
    assert k_gd_a != k_gd_b

    # Root #/list/share still deduplicates cleanly with base share URL
    assert NSM.canonical_netdisk_key("quark", "https://pan.quark.cn/s/abc#/list/share") == NSM.canonical_netdisk_key(
        "quark", "https://pan.quark.cn/s/abc"
    )


def test_share_probe_expired_patterns_ssrf_and_opt_out_capability(monkeypatch) -> None:
    # No false positive on JSON false/0 flags
    benign = '{"errno":0,"is_deleted":false,"deleted":0,"title":"ok"}'
    assert not any(p.search(benign) for p in SP.EXPIRED_PATTERNS)

    # Real deleted indicators still match
    assert any(p.search('{"is_deleted": true}') for p in SP.EXPIRED_PATTERNS)
    assert any(p.search("This share has been deleted by owner") for p in SP.EXPIRED_PATTERNS)

    # DNS private-IP SSRF blocked
    monkeypatch.setattr(
        SP.socket,
        "getaddrinfo",
        lambda host, *_a, **_kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.8", 0))]
        if host == "rebind.example"
        else [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))],
    )
    assert SP._is_private_host("https://rebind.example/s/1") is True
    assert SP._is_private_host("https://public.example/s/1") is False

    # Manual redirect loop blocks 302 -> 127.0.0.1
    class _FakeResp:
        def __init__(self, status_code, headers):
            self.status_code = status_code
            self.headers = headers
            self.encoding = "utf-8"
            self.apparent_encoding = "utf-8"

        def iter_content(self, chunk_size=16384):
            return iter(())

        def close(self):
            pass

    monkeypatch.setattr(
        SP.requests.Session,
        "get",
        lambda self, url, **kw: _FakeResp(302, {"Location": "http://127.0.0.1:8080/secret"}),
    )
    val, reason = SP._inspect_static_html("https://public.example/s/1", "lanzou", proxy=None, timeout=2.0, fetcher=None)
    assert val == NSM.VALIDITY_UNKNOWN and "重定向" in reason

    # detect_local_capability respects mode == "none" opt-out for token logins
    from cozone.core import cookies as _ck

    monkeypatch.setattr(_ck, "has_token_login", lambda plat: plat in ("aliyun", "pan123"))

    class _FakeChoice:
        def __init__(self, mode):
            self.mode = mode

    class _FakeSettings:
        def cookie_spec(self, _plat):
            return None

        def cookie_choice(self, plat):
            return _FakeChoice("none" if plat == "aliyun" else "saved")

    cap = SP.detect_local_capability(_FakeSettings())
    assert "pan123" in cap.logged_in_platforms
    assert "aliyun" not in cap.logged_in_platforms


def test_bt_source_health_blocks_private_dns_allows_literal_loopback(monkeypatch) -> None:
    ok_lb, is_lb, _ = BTH._validate_probe_target("http://127.0.0.1:8088/api")
    assert ok_lb is True and is_lb is True

    monkeypatch.setattr(
        BTH.socket,
        "getaddrinfo",
        lambda host, *_a, **_kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 0))]
        if host == "evil.localtest"
        else [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))],
    )
    ok_evil, _, err_evil = BTH._validate_probe_target("http://evil.localtest/")
    assert ok_evil is False and "private_ip" in err_evil

    ok_pub, is_lb_pub, _ = BTH._validate_probe_target("https://public-tracker.example/")
    assert ok_pub is True and is_lb_pub is False


# ---------------------------------------------------------------------------
# 3. Studio GUI Tests (Offscreen Qt)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def qapp():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _spin_until(qapp, pred, timeout_s: float = 3.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        qapp.processEvents()
        if pred():
            return
        time.sleep(0.01)
    qapp.processEvents()
    assert pred(), "condition did not settle before timeout"


def test_transfers_page_priority_toast_watch_limit_code_and_async_unpack(qapp, tmp_path: Path, monkeypatch) -> None:
    from PySide6.QtCore import QObject, Signal
    from cozone.core.scheduler import DONE, FAILED, QUEUED, TaskState
    from cozone.gui.studio.page_transfers import TransfersPage

    class _FakeSched:
        def __init__(self):
            self._lock = threading.RLock()
            self.tasks: dict[str, TaskState] = {}
            self.paused = False
            self.reindexed: list[str] = []
            self.front_calls: list[list[str]] = []
            self.back_calls: list[list[str]] = []

        def paused_platforms(self):
            return {}

        def total_speed(self) -> float:
            return 3_145_728.0  # 3 MB/s (includes BT xfer_down)

        def move_to_front(self, ids: list[str]):
            assert isinstance(ids, list)
            self.front_calls.append(list(ids))
            min_o = min((t.order for t in self.tasks.values()), default=0)
            for idx, tid in enumerate(ids):
                if tid in self.tasks:
                    self.tasks[tid].order = min_o - len(ids) + idx

        def move_to_back(self, ids: list[str]):
            assert isinstance(ids, list)
            self.back_calls.append(list(ids))
            max_o = max((t.order for t in self.tasks.values()), default=0)
            for idx, tid in enumerate(ids):
                if tid in self.tasks:
                    self.tasks[tid].order = max_o + 1 + idx

        def reindex_task(self, tid: str) -> bool:
            self.reindexed.append(tid)
            return True

    class _FakeSettings:
        def __init__(self, out_dir: Path):
            self.out_dir = str(out_dir)
            self.global_download_kb = 5120
            self.speed_limit_kb = 1024
            self.save_calls = 0

        def save(self):
            self.save_calls += 1

    class _FakeHost(QObject):
        tasks_updated = Signal()
        status_changed = Signal()
        bulk_changed = Signal()
        toast_requested = Signal(str)

        def __init__(self, out_dir: Path):
            super().__init__()
            self.sched = _FakeSched()
            self.s = _FakeSettings(out_dir)
            self._tasks_dirty = False
            self._bulk_store = None
            self._bulk_dispatcher = None
            self.toasts: list[str] = []
            self.toast_requested.connect(self.toasts.append)

        def retry_tasks(self, ids):
            return len(ids)

        def retry_all_failed(self):
            return 0

        def clear_finished(self):
            return 0

        def refresh_queued_specs(self):
            pass

        def bulk_batches(self):
            return []

    host = _FakeHost(tmp_path)
    t1 = TaskState(spec=TaskSpec(id="t1", url="https://pan.baidu.com/s/1aaa", platform="baidu", kind="single", out_dir=str(tmp_path)), status=QUEUED, order=1)
    t2 = TaskState(spec=TaskSpec(id="t2", url="https://pan.baidu.com/s/1bbb", platform="baidu", kind="single", out_dir=str(tmp_path)), status=QUEUED, order=2)
    t_fail = TaskState(spec=TaskSpec(id="tf", url="https://pan.baidu.com/s/1ccc", platform="baidu", kind="single", out_dir=str(tmp_path)), status=FAILED, order=3)
    host.sched.tasks = {"t1": t1, "t2": t2, "tf": t_fail}

    page = TransfersPage(host)
    page.refresh()

    # 1. Priority move uses list [st.id] and StudioTransferModel sorts by s.order
    page._move_queue_priority(t2, front=True)
    assert host.sched.front_calls == [["t2"]]
    queued_ids = [page.model.task_at(r).id for r in range(page.model.rowCount()) if page.model.task_at(r).status == QUEUED]
    assert queued_ids == ["t2", "t1"]

    page._move_queue_priority(t2, front=False)
    assert host.sched.back_calls == [["t2"]]
    queued_ids2 = [page.model.task_at(r).id for r in range(page.model.rowCount()) if page.model.task_at(r).status == QUEUED]
    assert queued_ids2 == ["t1", "t2"]

    # 2. Single-arg toast calls no longer fail on invalid level= kwarg
    page._retry_task_ids(["tf"])
    page._open_task_folder(TaskState(spec=TaskSpec(id="missing", url="https://x", platform="baidu", kind="single", out_dir=""), folder=""))
    assert any("异常任务" in m for m in host.toasts)
    assert any("尚未生成" in m for m in host.toasts)

    # 3. Watch speed limit saves & restores prior (global_download_kb, speed_limit_kb) and calls s.save()
    page._toggle_watch_speed_limit(True)
    assert host.s.global_download_kb == 2048 and host.s.speed_limit_kb == 2048
    assert host.s.save_calls == 1
    page._toggle_watch_speed_limit(False)
    assert host.s.global_download_kb == 5120 and host.s.speed_limit_kb == 1024
    assert host.s.save_calls == 2

    # 4. _apply_netdisk_code updates URL, calls reindex_task, marks _tasks_dirty
    host._tasks_dirty = False
    page._apply_netdisk_code(t_fail, "ab12")
    assert "pwd=ab12" in t_fail.spec.url
    assert "tf" in host.sched.reindexed
    assert host._tasks_dirty is True

    # 5. Async background unpack via FnWorker + PasswordVaultStore + opt-in trash_after_unpack_cb
    from cozone.core import settings as _settings_mod
    from cozone.core import trash as _trash_mod

    monkeypatch.setattr(_settings_mod, "app_dir", lambda: tmp_path)
    vault = AR.PasswordVaultStore(tmp_path)
    vault.remember("vault_secret_7", platform="lanzou")

    arc_dir = tmp_path / "dl_arc"
    arc_dir.mkdir()
    arc_zip = arc_dir / "pack.zip"
    arc_zip.write_bytes(_make_zipcrypto_entry("inside.txt", b"hello async unpack", "vault_secret_7"))

    worker_threads: list[int] = []
    orig_extract = AE.extract_archive_with_passwords

    def _spy_extract(*args, **kwargs):
        worker_threads.append(threading.get_ident())
        return orig_extract(*args, **kwargs)

    trashed_paths: list[str] = []
    monkeypatch.setattr(AE, "extract_archive_with_passwords", _spy_extract)
    monkeypatch.setattr(_trash_mod, "trash_files", lambda paths: (trashed_paths.extend(paths), {"trashed": list(paths), "missing": [], "failed": [], "cancelled": False})[1])
    from PySide6.QtGui import QDesktopServices
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda _u: True)

    t_done = TaskState(
        spec=TaskSpec(id="td", url="https://wwa.lanzouy.com/i1", platform="lanzou", kind="single", out_dir=str(tmp_path)),
        status=DONE,
        folder=str(arc_dir),
        cur_name="pack.zip",
    )
    page.trash_after_unpack_cb.setChecked(True)
    host.toasts.clear()
    page._extract_zip_task(arc_zip, task=t_done, sync=False)
    _spin_until(qapp, lambda: (arc_dir / "pack" / "inside.txt").is_file() and any("已安全解压" in m for m in host.toasts))
    assert worker_threads and worker_threads[0] != threading.get_ident()
    assert str(arc_zip) in trashed_paths

    # 6. Async post-queue extract_zip also runs on background FnWorker with PasswordVaultStore
    arc_dir2 = tmp_path / "dl_arc2"
    arc_dir2.mkdir()
    arc_zip2 = arc_dir2 / "post.zip"
    arc_zip2.write_bytes(_make_zipcrypto_entry("post.txt", b"post queue data", "vault_secret_7"))
    t_done2 = TaskState(
        spec=TaskSpec(id="td2", url="https://wwa.lanzouy.com/i2", platform="lanzou", kind="single", out_dir=str(tmp_path)),
        status=DONE,
        folder=str(arc_dir2),
        cur_name="post.zip",
    )
    idx_ext = page.post_action_combo.findData("extract_zip")
    page.post_action_combo.setCurrentIndex(idx_ext)
    worker_threads.clear()
    host.toasts.clear()
    page._run_post_queue_action([t_done2], sync=False)
    _spin_until(qapp, lambda: (arc_dir2 / "post" / "post.txt").is_file() and any("自动安全解压了 1 个" in m for m in host.toasts))
    assert worker_threads and worker_threads[0] != threading.get_ident()
    assert str(arc_zip2) in trashed_paths

    page.shutdown()
    page.deleteLater()
    qapp.processEvents()


def test_share_picker_dialog_features_and_done_cleanup(qapp) -> None:
    from cozone.gui.studio.share_picker_dialog import ShareFilePickerDialog

    files = (
        ND.NetdiskFile(fid="v1", name="ep01.mkv", size=1024 * 1024 * 500, rel_dir="Season1"),
        ND.NetdiskFile(fid="s1", name="ep01.srt", size=12 * 1024, rel_dir="Season1/Subs"),
        ND.NetdiskFile(fid="ad1", name="关注公众号防走丢.txt", size=1024, rel_dir=""),
        ND.NetdiskFile(fid="ad2", name="最新地址.url", size=256, rel_dir=""),
        ND.NetdiskFile(fid="p1", name="archive.part1.rar", size=1024 * 1024 * 100, rel_dir="Pack"),
        ND.NetdiskFile(fid="p2", name="archive.part2.rar", size=1024 * 1024 * 100, rel_dir="Pack"),
    )
    preview = NP.SharePreview(platform="quark", title="资源合集", url="https://pan.quark.cn/s/xyz", files=files, total_bytes=sum(f.size for f in files))

    dlg = ShareFilePickerDialog("https://pan.quark.cn/s/xyz", preview_fn=lambda *_a, **_kw: preview)
    _spin_until(qapp, lambda: dlg.table_model.rowCount() == 6)

    # Displays rel_dir/name
    shown = [dlg.table_model.data(dlg.table_model.index(r, 0)) for r in range(dlg.table_model.rowCount())]
    assert "Season1/ep01.mkv" in shown
    assert "Season1/Subs/ep01.srt" in shown

    # Strip ad/promo files unchecks ad1 & ad2 while keeping video, subtitle, and archives
    removed = dlg.strip_ad_promo_files()
    assert removed == 2
    assert set(dlg.selected_fids()) == {"v1", "s1", "p1", "p2"}

    # Filtered Select-All / Select-None only affect currently visible rows
    dlg.set_media_filter("video")
    assert dlg.table_model.rowCount() == 1
    dlg._select_none()
    assert "v1" not in dlg.selected_fids()
    assert "s1" in dlg.selected_fids()  # hidden subtitle stays checked!
    dlg._select_all()
    assert "v1" in dlg.selected_fids()

    # Split-archive completeness warning when only part1 is checked
    dlg.set_media_filter("archive")
    assert dlg.table_model.rowCount() == 2
    idx_p2 = dlg.table_model.index(1, 0)
    dlg.table_model.setData(idx_p2, 0, role=10)  # Qt.Unchecked (0), Qt.CheckStateRole (10)
    assert not dlg.split_warn_lbl.isHidden()
    assert "archive" in dlg.split_warn_lbl.text()
    dlg.table_model.setData(idx_p2, 2, role=10)  # Qt.Checked (2)
    assert dlg.split_warn_lbl.isHidden()

    # done() cancels/releases active worker cleanly on reject (Esc/Cancel)
    gate = threading.Event()
    dlg2 = ShareFilePickerDialog("https://pan.quark.cn/s/slow", preview_fn=lambda _u, _p, proxy=None, stop=None: (gate.wait(0.5), preview)[1])
    assert dlg2._worker is not None
    dlg2.reject()
    assert dlg2._closed is True
    assert dlg2._worker is None
    gate.set()
    dlg.deleteLater()
    dlg2.deleteLater()
    qapp.processEvents()


def test_capture_page_batch_preflight_unknown_web_token_login_and_dock(qapp, tmp_path: Path, monkeypatch) -> None:
    from PySide6.QtCore import QObject, Signal
    from cozone.core import cookies as _ck
    from cozone.core.input_analysis import candidates_from_text
    from cozone.core.platform_groups import ALL_NETDISK_SET
    from cozone.core.scheduler import DONE, RUNNING, TaskState
    from cozone.gui.studio.page_capture import CapturePage

    class _FakeChoice:
        def __init__(self, mode="saved"):
            self.mode = mode

    class _FakeSettings:
        def __init__(self, out_dir: Path):
            self.out_dir = str(out_dir)
            self.videos = True
            self.images = True
            self.audios = True
            self.documents = True
            self.captions = False
            self.incremental = True
            self.watch_clipboard = False
            self.default_max_items = 0
            self.stop_on_existing = 10
            self.modes = {"pan123": "saved", "aliyun": "none"}

        def cookie_spec(self, _plat):
            return None

        def cookie_choice(self, plat):
            return _FakeChoice(self.modes.get(plat, "saved"))

        def proxy_for(self, plat):
            return f"http://proxy-{plat}:8080"

        def save(self):
            pass

    class _FakeSched:
        def __init__(self):
            self.paused = False
            self.tasks: dict[str, TaskState] = {}

        def paused_platforms(self):
            return {}

        def total_speed(self) -> float:
            return 2_097_152.0  # 2 MB/s

    class _FakeHost(QObject):
        tasks_updated = Signal()
        status_changed = Signal()
        toast_requested = Signal(str)

        def __init__(self, out_dir: Path):
            super().__init__()
            self.s = _FakeSettings(out_dir)
            self.sched = _FakeSched()
            self.toasts: list[str] = []
            self.toast_requested.connect(self.toasts.append)

        def analyse_text(self, text: str) -> dict:
            cands = candidates_from_text(str(text or "").strip(), revision=1)
            plats = []
            for c in cands:
                if c.platform not in plats:
                    plats.append(c.platform)
            return {
                "count": len(cands),
                "candidates": cands,
                "platforms": plats,
                "needs_netdisk_code": any(c.platform in ALL_NETDISK_SET for c in cands),
                "has_bt": any(c.platform == "bt" for c in cands),
                "unpack_passwords": (),
                "semantic_summary": "",
            }

    monkeypatch.setattr(_ck, "has_token_login", lambda plat: plat in ("pan123", "aliyun"))

    # Batch probe returns: 1 expired, 1 ad shell, 2 valid mirrors of same movie (Baidu + Lanzou w/ recovered code)
    def _fake_batch_probe(hits, proxy=None, stop=None):
        out = {}
        for h in hits:
            if "dead" in h.url:
                out[h.key] = SP.ShareProbeResult(key=h.key, url=h.url, platform=h.platform, validity=NSM.VALIDITY_EXPIRED, reason="已失效")
            elif "adshell" in h.url:
                out[h.key] = SP.ShareProbeResult(key=h.key, url=h.url, platform=h.platform, validity=NSM.VALIDITY_VALID, suspected_ad=True, reason="疑似引流")
            elif h.platform == "baidu":
                out[h.key] = SP.ShareProbeResult(key=h.key, url=h.url, platform=h.platform, validity=NSM.VALIDITY_VALID, title="星际穿越.4K.Remux.mkv", password="bd99")
            else:
                out[h.key] = SP.ShareProbeResult(key=h.key, url=h.url, platform=h.platform, validity=NSM.VALIDITY_VALID, title="星际穿越.4K.Remux.mkv", password="lz88")
        return out

    host = _FakeHost(tmp_path)
    # Seed dock tasks with ended/started/order to verify total_speed & ordering
    host.sched.tasks = {
        "r1": TaskState(spec=TaskSpec(id="r1", url="magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567", platform="bt", kind="single", out_dir=str(tmp_path)), status=RUNNING, speed=0.0, started=100.0),
        "d_old": TaskState(spec=TaskSpec(id="d_old", url="https://pan.baidu.com/s/1old", platform="baidu", kind="single", out_dir=str(tmp_path)), status=DONE, cur_name="old.mp4", ended=10.0),
        "d_new": TaskState(spec=TaskSpec(id="d_new", url="https://pan.baidu.com/s/1new", platform="baidu", kind="single", out_dir=str(tmp_path)), status=DONE, cur_name="new.mp4", ended=99.0),
    }

    page = CapturePage(host, batch_probe_fn=_fake_batch_probe)
    page.show()
    qapp.processEvents()
    page._refresh_right_dock()
    assert "2.0MB/s" in page.queue_speed_lbl.text()
    assert page._recent_row_slots[0]["title_lbl"].text() == "new.mp4"

    # 1. Unknown http(s) URL shows friendly "网页链接" and activates scrape_web_btn
    page.link_edit.setPlainText("https://example-unknown-blog.invalid/article/123")
    page._refresh_analysis()
    assert "网页链接" in page.recog_lbl.text()
    assert "unknown" not in page.recog_lbl.text().lower()
    assert not page.scrape_web_btn.isHidden()

    # 2. Token login check shows "已登录" for pan123, respects opt-out mode == "none" for aliyun
    page.link_edit.setPlainText("https://www.123pan.com/s/abc-123")
    page._refresh_analysis()
    assert page.login_btn.text() == "已登录"

    page.link_edit.setPlainText("https://www.alipan.com/s/xyz999")
    page._refresh_analysis()
    assert page.login_btn.text() != "已登录"

    # 3. Multi-share batch pre-flight probe + auto-fill recovered codes + prune dead/ad + dedup best mirror
    pasted = "\n".join([
        "https://pan.baidu.com/s/1dead",
        "https://pan.quark.cn/s/adshell",
        "https://pan.baidu.com/s/1movie",
        "https://wwa.lanzouy.com/imovie",
    ])
    page.link_edit.setPlainText(pasted)
    page._refresh_analysis()
    assert not page.batch_probe_btn.isHidden()

    page.start_batch_preflight_probe()
    _spin_until(qapp, lambda: "验活结果" in page.batch_summary_lbl.text())
    summary = page.batch_summary_lbl.text()
    assert "有效 2" in summary and "失效 1" in summary and "引流疑似 1" in summary and "免登直下 1" in summary
    # Auto-filled recovered access codes
    cur_text = page.link_edit.toPlainText()
    assert "bd99" in cur_text and "lz88" in cur_text

    # Prune dead & ad links
    pruned = page.prune_dead_and_ad_links()
    assert pruned == 2
    after_prune = page.link_edit.toPlainText()
    assert "1dead" not in after_prune and "adshell" not in after_prune
    assert "1movie" in after_prune and "imovie" in after_prune

    # Dedup keeping best mirror (Lanzou login-free beats Baidu)
    deduped = page.dedup_keep_best_mirror()
    assert deduped == 1
    after_dedup = page.link_edit.toPlainText()
    assert "imovie" in after_dedup and "1movie" not in after_dedup

    page.shutdown()
    page.deleteLater()
    qapp.processEvents()
