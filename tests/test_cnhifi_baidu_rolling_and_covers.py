"""Offline regression tests for CNHiFi <-> Baidu Netdisk rolling streaming, WinZip AES, and cover sync."""
from __future__ import annotations

import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import struct
import threading
import time
from types import SimpleNamespace
import zlib

import pytest
import requests

from cozone.core import archive_extract as AE
from cozone.core import cinema_proxy as CP
from cozone.core import music_artwork as MA
from cozone.core import music_stream_bridge as MSB
from cozone.core import netdisk_preview as NP
from cozone.core.aggregation_models import CatalogItem
from cozone.core.cnhifi_account import CnhifiAccount
from cozone.core.cnhifi_music_provider import (
    _is_cnhifi_badge_image,
    extract_detail_metadata,
    parse_search_html,
)
from cozone.core.hires_site_template import HiResAlbumDetail, HiResNetdiskMirror, HiResTrack
from cozone.core.settings import LOGIN_PLATFORMS, Settings
from cozone.core.input_analysis import candidates_from_text
from cozone.engines.base import load_cookiejar
from cozone.engines.netdisk import NetdiskFile, text_unpack_pwd


# ---------------------------------------------------------------------------
# Pure-Python WinZip AE-2 (AES-256) ZIP builder for offline tests
# ---------------------------------------------------------------------------

def _aes_ctr_le_xor(key: bytes, data: bytes) -> bytes:
    """Encrypt/decrypt with WinZip AES-CTR (128-bit little-endian counter starting at 1)."""
    cipher = AE._AesEcbCipher(key)
    try:
        total = len(data)
        if total == 0:
            return b""
        n_blocks = (total + 15) // 16
        ctr_blocks = b"".join((i + 1).to_bytes(16, "little") for i in range(n_blocks))
        keystream = cipher.encrypt_ecb(ctr_blocks)
        return bytes(a ^ b for a, b in zip(data, keystream))
    finally:
        cipher.close()


def _build_winzip_ae2_zip(
    entries: list[tuple[str, bytes, int]],
    password: str,
    *,
    strength: int = 3,
    ae_version: int = 2,
) -> tuple[bytes, dict[str, tuple[int, int]]]:
    """Build a valid WinZip AE-1/AE-2 ZIP archive in memory.

    ``entries`` is a list of ``(filename, plaintext_bytes, inner_method)``
    where ``inner_method`` is ``0`` (Store) or ``8`` (Deflate).
    Returns ``(zip_bytes, {filename: (local_header_offset, end_offset)})``.
    """
    key_len = {1: 16, 2: 24, 3: 32}[strength]
    salt_len = key_len // 2
    pwd_bytes = password.encode("utf-8")

    buf = bytearray()
    cd_entries: list[bytes] = []
    offsets: dict[str, tuple[int, int]] = {}

    for idx, (name, plaintext, inner_method) in enumerate(entries):
        name_b = name.encode("utf-8")
        if inner_method == 8:
            co = zlib.compressobj(level=6, method=zlib.DEFLATED, wbits=-zlib.MAX_WBITS)
            raw_payload = co.compress(plaintext) + co.flush()
        else:
            raw_payload = plaintext

        salt = hashlib.sha256(f"salt-{idx}-{name}".encode("utf-8")).digest()[:salt_len]
        dk = hashlib.pbkdf2_hmac("sha1", pwd_bytes, salt, 1000, dklen=2 * key_len + 2)
        enc_key = dk[:key_len]
        mac_key = dk[key_len : 2 * key_len]
        pwd_verify = dk[2 * key_len : 2 * key_len + 2]

        ciphertext = _aes_ctr_le_xor(enc_key, raw_payload)
        auth_code = hmac.new(mac_key, ciphertext, hashlib.sha1).digest()[:10]
        comp_data = salt + pwd_verify + ciphertext + auth_code

        crc_val = 0 if ae_version == 2 else (zlib.crc32(plaintext) & 0xFFFFFFFF)
        extra_9901 = struct.pack("<HHH2sBH", 0x9901, 7, ae_version, b"AE", strength, inner_method)
        flags = 0x0001 | 0x0800  # encrypted + UTF-8 filename

        lh_off = len(buf)
        lfh = struct.pack(
            "<IHHHHHIIIHH",
            0x04034B50,
            51,
            flags,
            99,  # WinZip AES
            0,
            0,
            crc_val,
            len(comp_data),
            len(plaintext),
            len(name_b),
            len(extra_9901),
        )
        buf.extend(lfh)
        buf.extend(name_b)
        buf.extend(extra_9901)
        buf.extend(comp_data)
        offsets[name] = (lh_off, len(buf))

        cdfh = struct.pack(
            "<IHHHHHHIIIHHHHHII",
            0x02014B50,
            51,
            51,
            flags,
            99,
            0,
            0,
            crc_val,
            len(comp_data),
            len(plaintext),
            len(name_b),
            len(extra_9901),
            0,
            0,
            0,
            0,
            lh_off,
        )
        cd_entries.append(cdfh + name_b + extra_9901)

    cd_off = len(buf)
    cd_blob = b"".join(cd_entries)
    buf.extend(cd_blob)
    eocd = struct.pack(
        "<IHHHHIIH",
        0x06054B50,
        0,
        0,
        len(entries),
        len(entries),
        len(cd_blob),
        cd_off,
        0,
    )
    buf.extend(eocd)
    return bytes(buf), offsets


# ---------------------------------------------------------------------------
# Case 1: Dict cookie_spec loading + Baidu BDUSS/STOKEN propagation + unpack pwd
# ---------------------------------------------------------------------------

def test_load_cookiejar_dict_and_baidu_auth_bridge(tmp_path: Path):
    ck_file = tmp_path / "baidu_cookies.txt"
    ck_file.write_text(
        "# Netscape HTTP Cookie File\n"
        ".baidu.com\tTRUE\t/\tFALSE\t2099999999\tBDUSS\tfake_bduss_token_123\n"
        ".baidu.com\tTRUE\t/\tFALSE\t2099999999\tSTOKEN\tfake_stoken_456\n",
        encoding="utf-8",
    )

    spec_dict = {"mode": "file", "file": str(ck_file)}
    jar = load_cookiejar(spec_dict)
    assert jar is not None
    got_names = {c.name: c.value for c in jar}
    assert got_names["BDUSS"] == "fake_bduss_token_123"
    assert got_names["STOKEN"] == "fake_stoken_456"

    sess = requests.Session()
    try:
        assert NP.apply_cookie_spec(sess, spec_dict) is True
        assert sess.cookies.get("BDUSS") == "fake_bduss_token_123"
        assert sess.cookies.get("STOKEN") == "fake_stoken_456"
        assert NP.apply_cookie_spec(sess, None) is False
    finally:
        sess.close()

    # Verify Settings.cookie_spec("baidu") flows through resolve_direct_hires_stream
    fake_settings = SimpleNamespace(
        cookie_spec=lambda plat: spec_dict if plat == "baidu" else {},
        proxy_for=lambda _k: None,
    )
    assert MSB.has_netdisk_auth(fake_settings, "baidu") is True

    seen_cookies: dict[str, str] = {}

    class _FakeBaiduResolver:
        def __init__(self, http):
            seen_cookies["BDUSS"] = http.session.cookies.get("BDUSS") or ""
            seen_cookies["STOKEN"] = http.session.cookies.get("STOKEN") or ""

        def open_session(self, url: str, pwd: str):
            return {"url": url, "pwd": pwd}

        def download_link(self, _share, _file):
            return {"url": "https://cdn.example.invalid/file/noext_hash", "headers": {"User-Agent": "netdisk"}}

    detail = HiResAlbumDetail(
        site_id="cnhires",
        item_id="9001",
        title="Christmas Recipe - EP",
        artist="Various Artists",
        tracks=(HiResTrack(index=1, title="Christmas Recipe", duration_sec=210, spec="FLAC 24bit/48kHz"),),
        mirrors=(
            HiResNetdiskMirror(
                platform="baidu",
                platform_label="百度网盘",
                url="https://pan.baidu.com/s/1Ch4uCR72YciM4Wn4x3bnHQ?pwd=mxps",
                access_code="mxps",
                unzip_password="cndsd.com",
            ),
        ),
    )

    registered: list[dict[str, object]] = []

    class _FakeProxy:
        def register_audio_stream(self, url, *, headers=None, force_ffmpeg_wav=False, proxy=None, ext=""):
            registered.append({"url": url, "ext": ext, "wav": force_ffmpeg_wav})
            return f"http://127.0.0.1:45678/audio/tok/track.{ext or 'bin'}"

    flac_file = NetdiskFile(fid="101", name="01 Christmas Recipe.flac", size=35_000_000)
    res = MSB.resolve_direct_hires_stream(
        detail,
        track_index=0,
        settings=fake_settings,
        cinema_proxy=_FakeProxy(),
        staging_dir=tmp_path / "cache",
        list_files_fn=lambda _u, _p, **_kw: SimpleNamespace(files=[flac_file]),
        resolver_factory=lambda _plat, _url, http: _FakeBaiduResolver(http),
    )
    assert res["mode"] == "direct_lossless"
    assert seen_cookies == {"BDUSS": "fake_bduss_token_123", "STOKEN": "fake_stoken_456"}
    assert registered and registered[0]["ext"] == "flac"
    assert str(res["stream_url"]).endswith(".flac")

    # Verify expanded unpack password regex preserves legacy format and parses bracketed filename
    assert (
        text_unpack_pwd("【解压密码&官网cndsd.com】Various Artists - 2026 Winter With US.zip")
        == "cndsd.com"
    )
    assert text_unpack_pwd("链接 https://pan.baidu.com/s/1abc 提取码：ab12 解压密码：sidecar77") == "sidecar77"


# ---------------------------------------------------------------------------
# Case 2: Native WinZip AES-256 (AE-2) decryption without 7z.exe
# ---------------------------------------------------------------------------

def test_native_winzip_aes256_ae2_extraction_without_7z(tmp_path: Path):
    # Cross-check CNG and pure-Python AES-256 ECB output
    test_key = bytes(range(32))
    test_blk = bytes(range(16, 32))
    nr, words = AE._aes_expand_key_py(test_key)
    py_ct = AE._aes_encrypt_block_py(test_blk, nr, words)
    cng_cipher = AE._AesEcbCipher(test_key)
    try:
        assert cng_cipher.encrypt_ecb(test_blk) == py_ct
    finally:
        cng_cipher.close()

    flac_deflate = b"fLaC" + (b"\x01\x23\x45\x67\x89\xab\xcd\xef" * 10000)  # ~80 KiB (multi-chunk)
    flac_store = b"fLaC" + os.urandom(4099)  # non-block-aligned length

    zip_bytes, _offsets = _build_winzip_ae2_zip(
        [
            ("album/01. Christmas Recipe.flac", flac_deflate, 8),
            ("album/02. Store Track.flac", flac_store, 0),
        ],
        password="cndsd.com",
        strength=3,
        ae_version=2,
    )
    zpath = tmp_path / "encrypted_ae2.zip"
    zpath.write_bytes(zip_bytes)

    out_ok = tmp_path / "out_ok"
    dest_path, count, used_pwd = AE.extract_archive_with_passwords(
        zpath,
        out_ok,
        passwords=["wrong_pwd", "cndsd.com"],
        seven_zip="",
    )
    assert count == 2
    assert used_pwd == "cndsd.com"
    by_name = {p.name: p for p in dest_path.rglob("*") if p.is_file()}
    assert by_name["01. Christmas Recipe.flac"].read_bytes() == flac_deflate
    assert by_name["02. Store Track.flac"].read_bytes() == flac_store

    # Wrong password must fail cleanly without leaving decrypted partial files
    out_bad = tmp_path / "out_bad"
    with pytest.raises((ValueError, RuntimeError)):
        AE.extract_archive_with_passwords(
            zpath,
            out_bad,
            passwords=["nope1", "nope2"],
            seven_zip="",
        )
    leftover_files = [p for p in out_bad.rglob("*") if p.is_file()] if out_bad.exists() else []
    assert not leftover_files

    # max_total_bytes cap must reject oversized archive
    out_cap = tmp_path / "out_cap"
    with pytest.raises((ValueError, RuntimeError)):
        AE.extract_zip_safely(
            zpath,
            out_cap,
            password="cndsd.com",
            max_total_bytes=1024,
        )


# ---------------------------------------------------------------------------
# Case 3: Rolling single-track Range ZIP slicing + cache hit + LRU eviction
# ---------------------------------------------------------------------------

def test_rolling_single_track_zip_range_slicing_and_cache_lru(tmp_path: Path):
    tr1 = b"fLaC-TRACK-1-" + (b"A" * 16384)
    tr2 = b"fLaC-TRACK-2-" + (b"B" * 16384)
    tr3 = b"fLaC-TRACK-3-MIDNIGHT-" + (b"C" * 24576)
    tr4 = b"fLaC-TRACK-4-" + (b"D" * 16384)
    big_mv = b"\x00\x00\x00\x18ftypmp42" + os.urandom(512 * 1024)  # 512 KiB bundled MV

    zip_bytes, offsets = _build_winzip_ae2_zip(
        [
            ("01. Christmas Recipe.flac", tr1, 0),
            ("02. Christmas Candlelight.flac", tr2, 0),
            ("03. Close To Midnight (23_59).flac", tr3, 8),
            ("04. My Winter.flac", tr4, 0),
            ("05. Official.mp4", big_mv, 0),
        ],
        password="cndsd.com",
    )
    mv_start, mv_end = offsets["05. Official.mp4"]
    recorded_ranges: list[tuple[int, int]] = []
    lock = threading.Lock()

    class _RangeHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_GET(self):  # noqa: N802
            rng = self.headers.get("Range", "")
            total = len(zip_bytes)
            if rng.startswith("bytes="):
                spec = rng[6:].strip()
                if spec.startswith("-"):
                    suffix = int(spec[1:])
                    start = max(0, total - suffix)
                    end = total - 1
                else:
                    s_part, e_part = spec.split("-", 1)
                    start = int(s_part)
                    end = int(e_part) if e_part else total - 1
                end = min(end, total - 1)
                with lock:
                    recorded_ranges.append((start, end))
                chunk = zip_bytes[start : end + 1]
                self.send_response(206)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                self.send_header("Content-Length", str(len(chunk)))
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()
                self.wfile.write(chunk)
                return
            with lock:
                recorded_ranges.append((0, total - 1))
            self.send_response(200)
            self.send_header("Content-Length", str(total))
            self.end_headers()
            self.wfile.write(zip_bytes)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _RangeHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()

    try:
        cdn_state = {"url": f"http://127.0.0.1:{port}/album.zip?sign=aaa111&time=1000", "calls": 0}

        class _StubResolver:
            def open_session(self, url, pwd):
                return (url, pwd)

            def download_link(self, _share, _file):
                cdn_state["calls"] += 1
                return {"url": cdn_state["url"], "headers": {}}

        zip_file = NetdiskFile(
            fid="605569610834403",
            name="【解压密码&官网cndsd.com】Various Artists - 2026 Winter With US.zip",
            size=len(zip_bytes),
        )
        detail = HiResAlbumDetail(
            site_id="cnhires",
            item_id="2026",
            title="2026 Winter With US : Christmas Recipe - EP",
            artist="Various Artists",
            tracks=(
                HiResTrack(index=1, title="Christmas Recipe", duration_sec=200),
                HiResTrack(index=2, title="Christmas Candlelight", duration_sec=210),
                HiResTrack(index=3, title="Close To Midnight (23:59)", duration_sec=220),
                HiResTrack(index=4, title="My Winter", duration_sec=195),
            ),
            mirrors=(
                HiResNetdiskMirror(
                    platform="baidu",
                    platform_label="百度网盘",
                    url="https://pan.baidu.com/s/1Ch4uCR72YciM4Wn4x3bnHQ?pwd=mxps",
                    access_code="mxps",
                    unzip_password="",  # must auto-detect cndsd.com from filename!
                ),
            ),
        )
        staging = tmp_path / "hires_cache"
        fake_settings = SimpleNamespace(
            cookie_spec=lambda plat: {"mode": "file", "file": "x"} if plat == "baidu" else {},
            proxy_for=lambda _k: None,
        )

        # Play track index 2 ("Close To Midnight (23:59)" -> matches "03. Close To Midnight (23_59).flac")
        res = MSB.resolve_direct_hires_stream(
            detail,
            track_index=2,
            allow_audition_fallback=False,
            settings=fake_settings,
            staging_dir=staging,
            list_files_fn=lambda _u, _p, **_kw: SimpleNamespace(files=[zip_file]),
            resolver_factory=lambda _plat, _u, _h: _StubResolver(),
        )
        assert res["mode"] == "cached_lossless"
        out_path = Path(str(res["local_path"]))
        assert out_path.is_file()
        assert out_path.read_bytes() == tr3

        # Ensure only small tail + track 3 byte ranges were fetched; NEVER the 512 KiB MV interior
        assert recorded_ranges
        fetched_bytes = sum(e - s + 1 for s, e in recorded_ranges)
        assert fetched_bytes < len(zip_bytes) // 4
        mv_mid = (mv_start + mv_end) // 2
        assert not any(s <= mv_mid <= e for s, e in recorded_ranges)

        # Zero temp slice leftovers
        leftovers = [p for p in staging.rglob("*") if p.name.endswith((".slice.zip", ".tmp", ".part"))]
        assert not leftovers

        # Rotate signed CDN URL (?sign=...&time=...) -> must hit local cache with 0 extra HTTP/API calls
        req_count_before = len(recorded_ranges)
        resolver_calls_before = cdn_state["calls"]
        cdn_state["url"] = f"http://127.0.0.1:{port}/album.zip?sign=rotated_xyz&time=9999"
        res_cached = MSB.resolve_direct_hires_stream(
            detail,
            track_index=2,
            allow_audition_fallback=False,
            settings=fake_settings,
            staging_dir=staging,
            list_files_fn=lambda _u, _p, **_kw: SimpleNamespace(files=[zip_file]),
            resolver_factory=lambda _plat, _u, _h: _StubResolver(),
        )
        assert res_cached["mode"] == "cached_lossless"
        assert Path(str(res_cached["local_path"])).read_bytes() == tr3
        assert len(recorded_ranges) == req_count_before
        assert cdn_state["calls"] == resolver_calls_before

        # Extract 2 more tracks & verify rolling LRU eviction keeps newest max_tracks
        p0 = Path(
            str(
                MSB.resolve_direct_hires_stream(
                    detail,
                    track_index=0,
                    settings=fake_settings,
                    staging_dir=staging,
                    list_files_fn=lambda _u, _p, **_kw: SimpleNamespace(files=[zip_file]),
                    resolver_factory=lambda _plat, _u, _h: _StubResolver(),
                )["local_path"]
            )
        )
        time.sleep(0.02)
        p1 = Path(
            str(
                MSB.resolve_direct_hires_stream(
                    detail,
                    track_index=1,
                    settings=fake_settings,
                    staging_dir=staging,
                    list_files_fn=lambda _u, _p, **_kw: SimpleNamespace(files=[zip_file]),
                    resolver_factory=lambda _plat, _u, _h: _StubResolver(),
                )["local_path"]
            )
        )
        # Ensure deterministic mtime order: out_path oldest < p0 < p1 newest
        now = time.time()
        os.utime(out_path, (now - 30, now - 30))
        os.utime(p0, (now - 10, now - 10))
        os.utime(p1, (now, now))

        MSB.prune_hires_rolling_cache(staging, max_tracks=2, max_bytes=10 * 1024 * 1024)
        remaining = sorted(p.name for p in staging.rglob("*.flac"))
        assert len(remaining) == 2
        assert out_path.name not in remaining
        assert p0.name in remaining and p1.name in remaining
    finally:
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------------------
# Case 4: LocalCinemaProxy HEAD 403 -> GET Range: bytes=0-0 fallback + ext hint
# ---------------------------------------------------------------------------

def test_cinema_proxy_audio_ext_and_head_403_get_range_fallback():
    payload = b"fLaC" + bytes(i % 251 for i in range(4092))
    seen_methods: list[tuple[str, str]] = []

    class _AudioOriginHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_HEAD(self):  # noqa: N802
            seen_methods.append(("HEAD", self.headers.get("Range", "")))
            self.send_response(403)
            self.end_headers()

        def do_GET(self):  # noqa: N802
            rng = self.headers.get("Range", "")
            seen_methods.append(("GET", rng))
            total = len(payload)
            if rng.startswith("bytes="):
                s_part, e_part = rng[6:].split("-", 1)
                start = int(s_part)
                end = min(int(e_part) if e_part else total - 1, total - 1)
                chunk = payload[start : end + 1]
                self.send_response(206)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                self.send_header("Content-Length", str(len(chunk)))
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()
                self.wfile.write(chunk)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(total))
            self.end_headers()
            self.wfile.write(payload)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _AudioOriginHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    proxy = CP.LocalCinemaProxy()
    proxy.start()
    try:
        origin_url = f"http://127.0.0.1:{port}/file/opaque_hash_no_ext"
        local_url = proxy.register_audio_stream(origin_url, ext="flac")
        assert local_url.endswith(".flac")

        r_head = requests.head(local_url, timeout=5)
        assert r_head.status_code == 200
        assert r_head.headers.get("Content-Length") == str(len(payload))
        assert "flac" in (r_head.headers.get("Content-Type") or "").lower()
        assert r_head.headers.get("Accept-Ranges") == "bytes"
        assert ("HEAD", "") in seen_methods
        assert ("GET", "bytes=0-0") in seen_methods

        r_get = requests.get(local_url, headers={"Range": "bytes=0-15"}, timeout=5)
        assert r_get.status_code == 206
        assert r_get.content == payload[:16]
    finally:
        proxy.stop()
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------------------
# Case 5: Multi-<a> card cover/title sync, detail override, cookie scope & UI
# ---------------------------------------------------------------------------

def test_cnhifi_multi_anchor_badge_filter_and_detail_override(tmp_path: Path):
    cos_cover_1 = "https://hires-1317126120.cos.ap-guangzhou.myqcloud.com/2026/christmas_recipe.webp"
    cos_cover_2 = "https://hires-1317126120.cos.ap-guangzhou.myqcloud.com/2026/midnight_jazz.webp"

    # Hostnames containing "hires" must NEVER be misclassified as badge images
    assert _is_cnhifi_badge_image(cos_cover_1) is False
    assert _is_cnhifi_badge_image("https://hires.cnhifi.net/upload/covers/album99.webp") is False
    assert _is_cnhifi_badge_image("https://hires.cnhifi.net/static/hr.png") is True
    assert _is_cnhifi_badge_image("https://hires.cnhifi.net/static/hi-res.png") is True

    browse_html = f"""
    <html><body>
      <header><img src="/static/site_banner.jpg" alt="CNHiFi Banner"><h1>CNHiFi</h1></header>
      <div class="album-list">
        <div class="album-card">
          <div class="zhuanji_img">
            <a href="/show/?id=501">
              <img class="hr-icon" src="/static/hr.png" alt="Hi-Res" width="32" height="32">
              <img lay-src="{cos_cover_1}" alt="Hi-Res" />
            </a>
            <div class="cover-bg" style="background-image:url('{cos_cover_1}')"></div>
          </div>
          <div class="info">
            <a href="/show/?id=501" class="zhuanji_title">
              <span class="vipzs">VIP</span>2026 Winter With US : Christmas Recipe - EP
            </a>
            <div class="zhuanji_zz">Various Artists</div>
            <span class="bm">FLAC|48kHz/24bit</span>
          </div>
        </div>
        <div class="album-card">
          <div class="pic" style="background-image:url({cos_cover_2})">
            <a href="/show/?id=502"><img src="/static/hr.png" alt="Hi-Res"></a>
          </div>
          <div class="meta">
            <a href="/show/?id=502">Midnight Jazz Sessions</a>
            <span class="artist">Blue Trio</span>
            <span class="spec">DSD64</span>
          </div>
        </div>
      </div>
    </body></html>
    """.encode("utf-8")

    items = parse_search_html(browse_html)
    assert len(items) == 2
    assert items[0].item_id == "501"
    assert items[0].title == "2026 Winter With US : Christmas Recipe - EP"
    assert items[0].artwork_url == cos_cover_1
    assert items[0].creators == ("Various Artists",)
    assert items[0].formats == ("FLAC|48kHz/24bit",)

    assert items[1].item_id == "502"
    assert items[1].title == "Midnight Jazz Sessions"
    assert items[1].artwork_url == cos_cover_2
    assert items[1].creators == ("Blue Trio",)
    assert items[1].formats == ("DSD64",)

    # Detail page real cover MUST override stale HR badge item.artwork_url
    stale_item = CatalogItem(
        provider_id="cnhifi_music",
        item_id="501",
        kind="music",
        title="Hi-Res",
        artwork_url="https://hires.cnhifi.net/static/hr.png",
        source_url="https://hires.cnhifi.net/show/?id=501",
    )
    detail_html = f"""
    <html>
      <head><meta property="og:image" content="{cos_cover_1}"></head>
      <body>
        <div class="details_img">
          <img src="/static/hr.png" alt="Hi-Res">
          <img data-src="{cos_cover_1}" alt="Christmas Recipe">
        </div>
        <h1 class="details_name">2026 Winter With US : Christmas Recipe - EP</h1>
        <span class="from">Various Artists</span>
        <span class="biaoshi">FLAC|48kHz/24bit</span>
        <input id="copy" value="cndsd.com">
        <a href="https://pan.baidu.com/s/1Ch4uCR72YciM4Wn4x3bnHQ?pwd=mxps">百度网盘 提取码 mxps</a>
      </body>
    </html>
    """.encode("utf-8")
    meta = extract_detail_metadata(detail_html, item=stale_item)
    assert meta["cover_url"] == cos_cover_1
    assert meta["title"] == "2026 Winter With US : Christmas Recipe - EP"
    assert meta["unzip_password"] == "cndsd.com"

    # Detail page with ONLY badge image clears stale HR badge instead of keeping it
    badge_only_html = b"""
    <html><body>
      <img src="/static/hr.png" alt="Hi-Res">
      <h1 class="details_name">No Cover Album</h1>
    </body></html>
    """
    meta_empty = extract_detail_metadata(badge_only_html, item=stale_item)
    assert meta_empty["cover_url"] == ""

    # Same-origin cookie header must NEVER leak outside hires.cnhifi.net or spend quota
    acc = CnhifiAccount(root=tmp_path)
    acc._state = [
        {"name": "acc", "value": "u123", "expires": time.time() + 3600},
        {"name": "uid", "value": "99", "expires": time.time() + 3600},
    ]
    before_req = acc.daily_requests
    assert "acc=u123" in acc.same_origin_cookie_header("https://hires.cnhifi.net/upload/a.webp")
    assert acc.same_origin_cookie_header("https://thirdparty.example.invalid/upload/a.webp") == ""
    assert acc.same_origin_cookie_header(cos_cover_1) == ""
    assert acc.daily_requests == before_req

    # COS / alias Referer helper
    assert "cnhifi" in MA._referer_for_host("hires-1317126120.cos.ap-guangzhou.myqcloud.com")
    assert "cnhifi" in MA._referer_for_host("cnhires.com")
    assert "cnhifi" in MA._referer_for_host("cndsd.com")
    assert MA._referer_for_host("other-bucket.cos.ap-shanghai.myqcloud.com") == ""


def test_cnhifi_ui_download_handoff_auth_badges_and_accounts_focus(tmp_path: Path):
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    assert app is not None

    from cozone.gui.studio.accounts_overlay import AccountsDialog
    from cozone.gui.studio.music_detail_view import AlbumDetailView
    from cozone.gui.studio.page_cnhifi import CnHifiStandalonePage
    from cozone.gui.studio.page_music import MusicHubPage

    admitted: list[str] = []
    settings = Settings()
    fake_host = SimpleNamespace(
        s=settings,
        admit_text=lambda text, **_kw: admitted.append(text),
        refresh_queued_specs=lambda: None,
    )

    page = CnHifiStandalonePage(fake_host)
    try:
        emitted_dl: list[tuple[str, str]] = []
        page.download_requested.connect(lambda u, c: emitted_dl.append((u, c)))

        detail = HiResAlbumDetail(
            site_id="cnhires",
            item_id="501",
            title="2026 Winter With US : Christmas Recipe - EP",
            artist="Various Artists",
            mirrors=(
                HiResNetdiskMirror(
                    platform="baidu",
                    platform_label="百度网盘",
                    url="https://pan.baidu.com/s/1Ch4uCR72YciM4Wn4x3bnHQ?pwd=mxps",
                    access_code="mxps",
                    unzip_password="cndsd.com",
                ),
            ),
        )
        mixed_detail = HiResAlbumDetail(
            site_id="cnhires",
            item_id="501",
            title="2026 Winter With US : Christmas Recipe - EP",
            artist="Various Artists",
            mirrors=(
                HiResNetdiskMirror(
                    platform="quark",
                    platform_label="夸克网盘",
                    url="https://pan.quark.cn/s/realquark999",
                    access_code="q999",
                    unzip_password="cndsd.com",
                ),
                detail.mirrors[0],
            ),
        )
        # Showcase must never ship fake demo mirrors, and Baidu Netdisk must rank #1 over Quark
        assert all(not item.mirrors for item in page._showcase)
        page._on_detail_download_auto(mixed_detail)
        assert len(emitted_dl) == 1
        share_url, combined_code = emitted_dl[0]
        assert "pan.baidu.com/s/1Ch4uCR72YciM4Wn4x3bnHQ" in share_url
        assert "mxps" in combined_code
        assert "cndsd.com" in combined_code

        # Feed through MusicHubPage._on_cnhifi_download_requested and verify candidates_from_text
        stub_music = SimpleNamespace(
            _host=fake_host,
            _emit_toast=lambda _msg: None,
            submitted=SimpleNamespace(emit=lambda: None),
        )
        MusicHubPage._on_cnhifi_download_requested(stub_music, share_url, combined_code)
        assert len(admitted) == 1
        cands = candidates_from_text(admitted[0], revision=1)
        assert cands and cands[0].unpack_password == "cndsd.com"
    finally:
        page.close()
        page.deleteLater()

    # AlbumDetailView netdisk connectivity badges & play_mirror_requested signal
    dv = AlbumDetailView()
    try:
        played_mirrors: list[tuple[object, object]] = []
        dv.play_mirror_requested.connect(lambda d, m: played_mirrors.append((d, m)))
        dv.set_netdisk_auth_map({"baidu": False})
        dv.set_detail(detail)
        btn_texts_unauth = [b.text() for b in dv.findChildren(type(dv.back_btn))]
        assert "滚动防爆播放" in btn_texts_unauth
        assert "登录此网盘" in btn_texts_unauth

        dv.set_netdisk_auth_map({"baidu": True})
        btn_texts_auth = [b.text() for b in dv.findChildren(type(dv.back_btn))]
        assert "滚动防爆播放" in btn_texts_auth
        assert "登录此网盘" not in btn_texts_auth
        for b in dv.findChildren(type(dv.back_btn)):
            if b.text() == "滚动防爆播放":
                b.click()
                break
        assert len(played_mirrors) == 1
    finally:
        dv.close()
        dv.deleteLater()

    # AccountsDialog quick-login button on focus_platform="cnhifi" preserves _grid.count() contract
    dlg = AccountsDialog(fake_host, focus_platform="cnhifi")
    try:
        assert hasattr(dlg, "cnhifi_quick_btn")
        assert dlg._grid.count() == len(LOGIN_PLATFORMS)
    finally:
        dlg.close()
        dlg.deleteLater()


# ---------------------------------------------------------------------------
# Case 6: Baidu filemetas fallback resolves 302 edge URL BEFORE temp delete
# ---------------------------------------------------------------------------

def test_baidu_filemetas_fallback_resolves_redirect_before_delete(monkeypatch):
    from cozone.engines.baidu import BaiduResolver
    from cozone.engines.netdisk import NetdiskHttp, NetdiskSession
    from tests import site_server as SS

    pan, pcs, cdn = "pan.baidu.com", "d.pcs.baidu.com", "cdn.baidupcs.com"
    with SS.SiteServer() as site:
        SS.rewrite_transport(monkeypatch, site, [pan, "yun.baidu.com", pcs, cdn])
        site.add_json(pan, "/api/gettemplatevariable", {"errno": 0, "result": {"bdstoken": "tok1"}})
        site.add_json(pan, "/share/tplconfig", {"errno": -6})
        site.add_json(pan, "/api/quota", {"errno": 0, "total": 1024**3, "used": 0})
        site.add_json(pan, "/api/create", {"errno": 0}, method="POST")
        site.add_json(
            pan,
            "/share/transfer",
            {"errno": 0, "extra": {"list": [{"to": "/COZONE临时转存/tr_1/album.zip"}]}},
            method="POST",
        )
        # locatedownload rejects stale static psign -> triggers _filemetas_download
        site.add_json(
            pcs,
            "/rest/2.0/pcs/file",
            {"errno": 31326, "error_msg": "anti hotlink"},
            method="POST",
            query={"method": "locatedownload"},
        )
        dlink = f"https://{pcs}/file/dispatch_hash?fid=123-456"
        signed_edge = f"https://{cdn}/file/signed_edge.zip?sign=ok&time=9999"
        site.add_json(pan, "/api/filemetas", {"errno": 0, "info": [{"dlink": dlink}]})

        deleted_flag = {"done": False}

        def _dispatch(_hit):
            # Must resolve 302 while the temp copy still exists in /COZONE临时转存
            if deleted_flag["done"]:
                return 404, {"Content-Type": "text/plain"}, b"deleted too early"
            return 302, {"Location": signed_edge}, b""

        def _edge(_hit):
            return 206, {"Content-Range": "bytes 0-0/1024", "Content-Length": "1"}, b"P"

        def _delete(_hit):
            deleted_flag["done"] = True
            return 200, {"Content-Type": "application/json"}, b'{"errno":0}'

        site.add(pcs, "/file/dispatch_hash", _dispatch, method="GET")
        site.add(cdn, "/file/signed_edge.zip", _edge, method="GET")
        site.add(pan, "/api/filemanager", _delete, method="POST", query={"opera": "delete"})

        sess = requests.Session()
        sess.cookies.set("BDUSS", "bduss-ok", domain=".baidu.com", path="/")
        resolver = BaiduResolver(NetdiskHttp(sess, timeout=5.0))
        share = NetdiskSession(
            platform="baidu",
            share_id="abc123",
            title="t",
            pwd="mxps",
            state={"sekey": "sk", "share_id": "111", "uk": "222"},
        )
        with SS.local_only(site) as guard:
            link = resolver.download_link(share, NetdiskFile(fid="999", name="album.zip", size=200_000_000, token="999"))
            assert guard.count == 0
        assert link.url == signed_edge
        assert link.headers["User-Agent"] == "pan.baidu.com"
        assert "BDUSS=bduss-ok" in link.headers["Cookie"]
        assert deleted_flag["done"] is True
        paths = [h.path for h in site.hits]
        assert paths.index("/file/dispatch_hash") < paths.index("/api/filemanager")
        assert paths.index("/file/signed_edge.zip") < paths.index("/api/filemanager")


# ---------------------------------------------------------------------------
# Case 7: Explicit byte-range EOCD, 200 OK oversize abort & domestic proxy order
# ---------------------------------------------------------------------------

def test_zip_range_explicit_offsets_and_200_oversize_abort():
    zip_bytes, _offsets = _build_winzip_ae2_zip(
        [("01. Leyenda.flac", b"fLaC" + (b"\x55" * 4096), 0)],
        password="cndsd.com",
    )
    seen_ranges: list[str] = []

    class _StrictRangeHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_GET(self):  # noqa: N802
            if self.path == "/ignore_range.zip":
                # Simulate a server ignoring Range and returning a 500 MB 200 OK body
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(500 * 1024 * 1024))
                self.end_headers()
                try:
                    self.wfile.write(b"\x00" * 4096)
                except OSError:
                    pass
                return
            rng = self.headers.get("Range", "")
            seen_ranges.append(rng)
            if not rng.startswith("bytes=") or rng.startswith("bytes=-"):
                # Reject suffix range with 400 (like strict Baidu PCS edge nodes)
                self.send_response(400)
                self.end_headers()
                return
            s_part, e_part = rng[6:].split("-", 1)
            start = int(s_part)
            end = min(int(e_part), len(zip_bytes) - 1)
            chunk = zip_bytes[start : end + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(zip_bytes)}")
            self.send_header("Content-Length", str(len(chunk)))
            self.end_headers()
            self.wfile.write(chunk)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _StrictRangeHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        tracks = MSB.inspect_remote_zip_tracks(
            f"http://127.0.0.1:{port}/album.zip",
            file_size=len(zip_bytes),
        )
        assert len(tracks) == 1
        assert tracks[0]["basename"] == "01. Leyenda.flac"
        assert seen_ranges and not seen_ranges[0].startswith("bytes=-")

        t0 = time.monotonic()
        with pytest.raises(ValueError, match="忽略 Range"):
            MSB._default_range_get(
                f"http://127.0.0.1:{port}/ignore_range.zip",
                "bytes=0-65535",
                {},
                timeout=5.0,
            )
        assert (time.monotonic() - t0) < 1.5
    finally:
        srv.shutdown()
        srv.server_close()

    # Domestic netdisks prefer direct first under 'global' policy, and honor 'custom' / 'direct'
    s_global = SimpleNamespace(proxy_for=lambda _p: "http://127.0.0.1:7890", proxy_policy={"baidu": "global"})
    assert MSB._candidate_proxies_for(s_global, "baidu") == [None, "http://127.0.0.1:7890"]
    s_custom = SimpleNamespace(proxy_for=lambda _p: "http://127.0.0.1:8888", proxy_policy={"baidu": "custom"})
    assert MSB._candidate_proxies_for(s_custom, "baidu") == ["http://127.0.0.1:8888", None]
    s_direct = SimpleNamespace(proxy_for=lambda _p: "http://127.0.0.1:7890", proxy_policy={"baidu": "direct"})
    assert MSB._candidate_proxies_for(s_direct, "baidu") == [None]


# ---------------------------------------------------------------------------
# Case 8: TimeoutError on slice skips full ZIP download & RAR ETA guard aborts fast
# ---------------------------------------------------------------------------

def test_slice_timeout_skips_full_download_and_rar_eta_guard(tmp_path: Path, monkeypatch):
    full_dl_called = {"count": 0}
    fake_zip_tracks = [
        {
            "name": "01. Track.flac",
            "basename": "01. Track.flac",
            "ext": "flac",
            "size": 30_000_000,
            "compressed_size": 30_000_000,
            "is_audio": True,
            "is_lossless": True,
        }
    ]
    monkeypatch.setattr(MSB, "inspect_remote_zip_tracks", lambda *a, **kw: fake_zip_tracks)

    def _slow_slice(*_a, **_kw):
        raise TimeoutError("网盘当前限速过慢（80 KB/s，单曲预计还需 350 秒）")

    def _forbidden_full(*_a, **_kw):
        full_dl_called["count"] += 1
        raise AssertionError("must not fall through to whole-archive download after slice TimeoutError")

    monkeypatch.setattr(MSB, "unpack_single_zip_track_via_range", _slow_slice)
    monkeypatch.setattr(MSB, "progressive_unpack_first_track", _forbidden_full)

    detail = HiResAlbumDetail(
        site_id="cnhires",
        item_id="777",
        title="Slow Album",
        artist="Artist",
        tracks=(HiResTrack(index=1, title="Track"),),
        mirrors=(
            HiResNetdiskMirror(
                platform="baidu",
                platform_label="百度网盘",
                url="https://pan.baidu.com/s/1slowshare?pwd=abcd",
                access_code="abcd",
            ),
        ),
    )
    zip_file = NetdiskFile(fid="1", name="Slow.zip", size=400_000_000)
    statuses: list[str] = []
    res = MSB.resolve_direct_hires_stream(
        detail,
        allow_audition_fallback=False,
        staging_dir=tmp_path / "cache1",
        list_files_fn=lambda _u, _p, **_kw: SimpleNamespace(files=[zip_file]),
        resolver_factory=lambda _pl, _u, _h: SimpleNamespace(
            open_session=lambda u, p: (u, p),
            download_link=lambda _s, _f: {"url": "http://127.0.0.1:1/slow.zip", "headers": {}},
        ),
        on_status=statuses.append,
    )
    assert res["mode"] == "unavailable"
    assert "限速过慢" in str(res["reason"])
    assert full_dl_called["count"] == 0
    assert any("读取原盘目录" in s for s in statuses)

    # Restore real progressive_unpack_first_track to verify slow 500 MB RAR ETA guard
    monkeypatch.undo()

    class _SlowRarHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "application/x-rar-compressed")
            self.send_header("Content-Length", str(500 * 1024 * 1024))
            self.end_headers()
            try:
                for _ in range(30):
                    self.wfile.write(b"R" * 4096)
                    self.wfile.flush()
                    time.sleep(0.05)
            except OSError:
                pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _SlowRarHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    rar_statuses: list[str] = []
    rar_cache = tmp_path / "cache_rar"
    try:
        t0 = time.monotonic()
        with pytest.raises(TimeoutError, match="RAR"):
            MSB.progressive_unpack_first_track(
                f"http://127.0.0.1:{port}/album.rar",
                filename="Flauta Andina.rar",
                staging_dir=rar_cache,
                known_size=500 * 1024 * 1024,
                on_status=rar_statuses.append,
                online_play_budget_s=2.0,
                eta_probe_delay_s=0.15,
            )
        assert (time.monotonic() - t0) < 3.0
        assert any("整盘 RAR" in s for s in rar_statuses)
        assert not list(rar_cache.rglob("*.rar"))
    finally:
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------------------
# Case 9: Tracklist &amp; unescape, hidden 47940 watermark strip & strict match
# ---------------------------------------------------------------------------

def test_cnhifi_tracklist_unescapes_entities_and_strips_hidden_watermarks():
    from cozone.gui.studio.page_cnhifi import CnHifiStandalonePage

    raw_html = """
    <html><body>
      <h1 class="details_name">Flauta Andina - 20th Century Music for Flute &amp; Piano</h1>
      <span class="from">Daniel Velasco</span>
      <span class="biaoshi">FLAC|48kHz/24bit</span>
      <input id="copy" value="cndsd.com" style="display:none">
      <div class="details_miaoshu">
        简介 1. Leyenda incásica (Sixto María Durán Cárdenas)<br>
        02. Suite for Flute &amp; Piano: I. Mi poncho (Jacinto Freire)<br>
        03. Suite for Flute &amp; Piano: II<span style="display:none">47940</span>. El pajonal (Jacinto Freire)<br>
        04. Suite for Flute &amp; Piano: III<span class="jammer">x<span>47940</span>y</span>. El Cóndor (Jacinto Freire)
      </div>
    </body></html>
    """.encode("utf-8")

    meta = extract_detail_metadata(raw_html)
    assert meta["unzip_password"] == "cndsd.com"
    assert "47940" not in str(meta["description"])
    titles = [str(t["title"]) for t in meta["tracks"]]
    assert "Suite for Flute & Piano: I. Mi poncho (Jacinto Freire)" in titles
    assert "Suite for Flute & Piano: II. El pajonal (Jacinto Freire)" in titles
    assert "Suite for Flute & Piano: III. El Cóndor (Jacinto Freire)" in titles
    assert all("&amp;" not in t and "47940" not in t for t in titles)

    # Strict FreeMusicHub verification rejects unrelated same-title track ("lofi/16")
    wrong_cand = SimpleNamespace(title="Christmas Recipe", artist="lofi/16", duration_s=200)
    right_cand = SimpleNamespace(title="Christmas Recipe", artist="Apink / Whee In", duration_s=200)
    desc = "Apink(초롱, 보미, 남주, 하영), 휘인(Whee In), 후이(HUI) Christmas Recipe"
    assert (
        CnHifiStandalonePage._is_verified_online_match(
            wrong_cand,
            want_title="Christmas Recipe",
            want_dur=0,
            artist_raw="Various Artists",
            description=desc,
            normalize_fn=MSB._normalize_track_key,
        )
        is False
    )
    assert (
        CnHifiStandalonePage._is_verified_online_match(
            right_cand,
            want_title="Christmas Recipe",
            want_dur=0,
            artist_raw="Various Artists",
            description=desc,
            normalize_fn=MSB._normalize_track_key,
        )
        is True
    )


# ---------------------------------------------------------------------------
# Case 10: Baidu SVIP locatedownload ver=2.0 multi-mirror fallback
# ---------------------------------------------------------------------------

def test_baidu_svip_locate_v2_returns_multiple_mirrors_before_delete(monkeypatch):
    from cozone.engines.baidu import BaiduResolver
    from cozone.engines.netdisk import NetdiskHttp, NetdiskSession
    from tests import site_server as SS

    pan, pcs = "pan.baidu.com", "d.pcs.baidu.com"
    m1, m2 = "allall01.baidupcs.com", "qdall01.baidupcs.com"
    with SS.SiteServer() as site:
        SS.rewrite_transport(monkeypatch, site, [pan, "yun.baidu.com", pcs, m1, m2])
        site.add_json(pan, "/api/gettemplatevariable", {"errno": 0, "result": {"bdstoken": "tok-svip"}})
        site.add_json(pan, "/share/tplconfig", {"errno": -6})
        site.add_json(pan, "/api/quota", {"errno": 0, "total": 10 * 1024**3, "used": 0})
        site.add_json(pan, "/api/create", {"errno": 0}, method="POST")
        site.add_json(
            pan,
            "/share/transfer",
            {"errno": 0, "extra": {"list": [{"to": "/COZONE临时转存/tr_svip/jay.zip"}]}},
            method="POST",
        )
        # POST ver=4.0 returns stale-signature refusal
        site.add_json(
            pcs,
            "/rest/2.0/pcs/file",
            {"errno": 31326, "error_msg": "stale psign"},
            method="POST",
            query={"method": "locatedownload"},
        )
        u1 = f"https://{m1}/file/jay.zip?sign=svip1"
        u2 = f"https://{m2}/file/jay.zip?sign=svip2"
        # GET ver=2.0 succeeds with multiple SVIP mirror URLs
        site.add_json(
            pcs,
            "/rest/2.0/pcs/file",
            {"errno": 0, "urls": [{"url": u1, "encrypt": 0}, {"url": u2, "encrypt": 0}]},
            method="GET",
            query={"method": "locatedownload", "ver": "2.0"},
        )
        site.add(m1, "/file/jay.zip", b"P", status=206, headers={"Content-Range": "bytes 0-0/1024"})
        site.add_json(pan, "/api/filemanager", {"errno": 0}, method="POST", query={"opera": "delete"})

        sess = requests.Session()
        sess.cookies.set("BDUSS", "svip-bduss", domain=".baidu.com", path="/")
        resolver = BaiduResolver(NetdiskHttp(sess, timeout=5.0))
        share = NetdiskSession(
            platform="baidu",
            share_id="rpw3cmnJRw",
            title="jay",
            pwd="mgm5",
            state={"sekey": "sk", "share_id": "111", "uk": "222"},
        )
        with SS.local_only(site) as guard:
            link = resolver.download_link(share, NetdiskFile(fid="888", name="jay.zip", size=600_000_000, token="888"))
            assert guard.count == 0
        assert link.url == u1
        assert link.mirrors == (u1, u2)
        assert link.headers["User-Agent"] == "netdisk;P2SP;3.0.20.138"
        assert "BDUSS=svip-bduss" in link.headers["Cookie"]
        paths = [(h.method, h.host, h.path) for h in site.hits]
        assert paths.index(("GET", m1, "/file/jay.zip")) < paths.index(("POST", pan, "/api/filemanager"))


# ---------------------------------------------------------------------------
# Case 11: 16-way parallel HTTP Range slicing across mirrors (WinZip AE-2 WAV)
# ---------------------------------------------------------------------------

def test_parallel_16way_range_slicing_across_mirrors_reassembles_ae2_wav(tmp_path: Path):
    wav_payload = b"RIFF" + os.urandom(3 * 1024 * 1024 + 137)  # ~3.0 MiB (> 256 KiB + 512 KiB segments)
    zip_bytes, _offsets = _build_winzip_ae2_zip(
        [("01. Intro.wav", b"RIFF-intro", 0), ("08. 手写的从前.wav", wav_payload, 0)],
        password="cndsd.com",
    )
    hit_paths: list[str] = []
    inflight = {"cur": 0, "peak": 0}
    lock = threading.Lock()

    class _MirrorRangeHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_GET(self):  # noqa: N802
            rng = self.headers.get("Range", "")
            with lock:
                hit_paths.append(self.path)
                inflight["cur"] += 1
                if inflight["cur"] > inflight["peak"]:
                    inflight["peak"] = inflight["cur"]
            try:
                time.sleep(0.05)
                s_part, e_part = rng[6:].split("-", 1)
                start = int(s_part)
                end = min(int(e_part), len(zip_bytes) - 1)
                chunk = zip_bytes[start : end + 1]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(zip_bytes)}")
                self.send_header("Content-Length", str(len(chunk)))
                self.end_headers()
                self.wfile.write(chunk)
            finally:
                with lock:
                    inflight["cur"] -= 1

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _MirrorRangeHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        m_urls = [
            f"http://127.0.0.1:{port}/m0/jay.zip",
            f"http://127.0.0.1:{port}/m1/jay.zip",
            f"http://127.0.0.1:{port}/m2/jay.zip",
        ]
        ztracks = MSB.inspect_remote_zip_tracks(m_urls[0], file_size=len(zip_bytes))
        statuses: list[str] = []
        detail = HiResAlbumDetail(
            site_id="cnhires",
            item_id="888",
            title="哎呦，不错哦",
            artist="周杰伦",
            tracks=(HiResTrack(index=1, title="手写的从前"),),
        )
        staging = tmp_path / "par_cache"
        res = MSB.unpack_single_zip_track_via_range(
            m_urls[0],
            ztracks,
            detail=detail,
            track_index=0,
            filename="jay.zip",
            mirror_urls=m_urls,
            unzip_password="cndsd.com",
            staging_dir=staging,
            on_status=statuses.append,
            max_workers=8,
        )
        assert res["mode"] == "cached_lossless"
        out_wav = Path(str(res["local_path"]))
        assert out_wav.read_bytes() == wav_payload
        assert inflight["peak"] >= 2
        assert {"/m0/jay.zip", "/m1/jay.zip", "/m2/jay.zip"}.issubset(set(hit_paths))
        assert any("线程" in s for s in statuses)
        assert not list(staging.rglob("*.slice.zip"))
    finally:
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------------------
# Case 12: CSS <style> hidden UID watermark strip & honest authed status copy
# ---------------------------------------------------------------------------

def test_cnhifi_stylesheet_hidden_uid_watermark_stripped():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    assert app is not None
    from cozone.gui.studio.page_cnhifi import CnHifiStandalonePage

    html_doc = """
    <html>
      <head>
        <style>
          .rnd_uid_47 { display: none; }
          .zero_f { font-size: 0px; opacity: 0; }
        </style>
      </head>
      <body>
        <h1 class="details_name">哎呦，不错哦 [SHM-CD] 日版</h1>
        <span class="from">周杰伦</span>
        <div class="details_miaoshu">
          简介 7. 我要夏天 (fe<span class="rnd_uid_47">47940</span>at. 杨瑞代) 代表作《<i class="zero_f">47940</i>鞋子特大号》<br>
          07. 我要夏天 (fe<span class="rnd_uid_47">47940</span>at. 杨瑞代)<br>
          09. <i class="zero_f">47940</i>鞋子特大号
        </div>
      </body>
    </html>
    """.encode("utf-8")
    meta = extract_detail_metadata(html_doc)
    assert "47940" not in str(meta["description"])
    assert "feat. 杨瑞代" in str(meta["description"])
    assert "《鞋子特大号》" in str(meta["description"])
    titles = [str(t["title"]) for t in meta["tracks"]]
    assert "我要夏天 (feat. 杨瑞代)" in titles
    assert "鞋子特大号" in titles

    # Honest fallback copy when user IS logged into Baidu
    authed_host = SimpleNamespace(
        s=SimpleNamespace(
            cookie_spec=lambda p: {"mode": "file", "file": "x"} if p == "baidu" else None,
            proxy_for=lambda _k: None,
        )
    )
    stub = SimpleNamespace(_host=authed_host)
    msg_authed = CnHifiStandalonePage._format_audition_fallback_status(stub, "速度较慢", "baidu")
    assert "原盘直连受限" in msg_authed
    assert "网盘未连通" not in msg_authed
    assert "登录此网盘" not in msg_authed

    unauthed_host = SimpleNamespace(
        s=SimpleNamespace(cookie_spec=lambda _p: None, proxy_for=lambda _k: None)
    )
    stub_no = SimpleNamespace(_host=unauthed_host)
    msg_no = CnHifiStandalonePage._format_audition_fallback_status(stub_no, "未登录", "baidu")
    assert "网盘未登录" in msg_no
    assert "登录此网盘" in msg_no
