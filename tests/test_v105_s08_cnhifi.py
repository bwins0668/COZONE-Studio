"""S08 TDD regression suite: CNHiFi generation cancellation, stream bridge atomic cache & 4-theme adaptation."""
from __future__ import annotations

import ast
import io
import json
import os
from pathlib import Path
import re
import threading
import time
from types import SimpleNamespace
import zipfile

import pytest

from cozone.core import archive_extract as AE
from cozone.core import music_stream_bridge as MSB
from cozone.core import settings as S
from cozone.core.hires_site_template import HiResAlbumDetail, HiResNetdiskMirror, HiResTrack


def _srgb_channel(c: int) -> float:
    v = c / 255.0
    return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4


def _wcag_contrast(fg, bg) -> float:
    from PySide6.QtGui import QColor

    c1 = QColor(fg)
    c2 = QColor(bg)
    l1 = 0.2126 * _srgb_channel(c1.red()) + 0.7152 * _srgb_channel(c1.green()) + 0.0722 * _srgb_channel(c1.blue())
    l2 = 0.2126 * _srgb_channel(c2.red()) + 0.7152 * _srgb_channel(c2.green()) + 0.0722 * _srgb_channel(c2.blue())
    hi, lo = (l1, l2) if l1 >= l2 else (l2, l1)
    return (hi + 0.05) / (lo + 0.05)


def _make_plain_zip(entries: list[tuple[str, bytes]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
        for name, payload in entries:
            zf.writestr(name, payload)
    return buf.getvalue()


def _make_page_and_host(tmp_path: Path, monkeypatch):
    from PySide6.QtWidgets import QApplication
    from cozone.gui.studio.page_cnhifi import CnHifiStandalonePage

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(S, "app_dir", lambda: tmp_path / "app")
    (tmp_path / "app").mkdir(parents=True, exist_ok=True)
    host = SimpleNamespace(
        s=SimpleNamespace(out_dir=str(tmp_path / "dl"), proxy_for=lambda _k: "", cookie_spec=lambda _p: None),
        admit_text=lambda *_a, **_kw: None,
        toast_requested=SimpleNamespace(emit=lambda _m: None),
    )
    page = CnHifiStandalonePage(host)
    return app, page, host


def _wait_until(pred, timeout_s: float = 4.0) -> bool:
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if app is not None:
            app.processEvents()
        if pred():
            return True
        time.sleep(0.015)
    return bool(pred())


# ---------------------------------------------------------------------------
# 1. Stream Bridge: Atomic cache persistence (zero bare writes) & rollback
# ---------------------------------------------------------------------------

def test_music_stream_bridge_has_zero_bare_write_text_or_write_bytes():
    src_path = Path(MSB.__file__).resolve()
    tree = ast.parse(src_path.read_text(encoding="utf-8-sig"))
    bare_calls: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in ("write_text", "write_bytes"):
                bare_calls.append(f"{src_path.name}:{node.lineno}: .{node.func.attr}()")
    assert not bare_calls, f"Bare write_text/write_bytes remain in music_stream_bridge.py: {bare_calls}"


def test_atomic_manifest_and_cd_cache_preserve_existing_on_replace_failure(tmp_path: Path, monkeypatch):
    job_dir = tmp_path / "job_atomic"
    job_dir.mkdir(parents=True)

    tracks_v1 = [
        {"name": "01. A.flac", "basename": "01. A.flac", "ext": "flac", "size": 1000, "is_audio": True, "is_lossless": True}
    ]
    tracks_v2 = [
        {"name": "02. B.flac", "basename": "02. B.flac", "ext": "flac", "size": 2000, "is_audio": True, "is_lossless": True}
    ]
    MSB._save_zip_manifest(job_dir, tracks_v1)
    manifest_path = job_dir / "tracks_manifest.json"
    assert manifest_path.is_file()
    v1_bytes = manifest_path.read_bytes()

    # Inject ENOSPC on os.replace -> existing valid manifest MUST stay intact and zero .tmp leftovers remain
    def _fail_replace(_src, _dst):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "replace", _fail_replace)
    MSB._save_zip_manifest(job_dir, tracks_v2)
    assert manifest_path.read_bytes() == v1_bytes
    assert not list(job_dir.glob("*.tmp"))

    # Also test _save_extracted_manifest and _save_zip_cd_cache preserve old data on failure
    monkeypatch.undo()
    p1 = job_dir / "01. A.flac"
    p1.write_bytes(b"fLaC1234")
    MSB._save_extracted_manifest(job_dir, [p1])
    ext_path = job_dir / "extracted_manifest.json"
    ext_v1 = ext_path.read_bytes()

    fake_cdfh = b"PK\x01\x02" + b"\x00" * 50
    MSB._save_zip_cd_cache(job_dir, "album.zip", 12345, [{"name": "01. A.flac", "raw_cdfh": fake_cdfh}])
    cd_path = job_dir / "zip_cd_cache.json"
    cd_v1 = cd_path.read_bytes()

    monkeypatch.setattr(os, "replace", _fail_replace)
    p2 = job_dir / "02. B.flac"
    p2.write_bytes(b"fLaC5678")
    MSB._save_extracted_manifest(job_dir, [p2])
    MSB._save_zip_cd_cache(job_dir, "album2.zip", 99999, [{"name": "02. B.flac", "raw_cdfh": fake_cdfh}])
    assert ext_path.read_bytes() == ext_v1
    assert cd_path.read_bytes() == cd_v1
    assert not list(job_dir.glob("*.tmp"))


def test_download_range_parallel_atomic_write_preserves_target_on_error(tmp_path: Path, monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    payload = b"PK\x03\x04" + b"X" * 4096

    class _Short206Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_GET(self):  # noqa: N802
            if self.path == "/unknown_total":
                self.send_response(206)
                self.send_header("Content-Range", f"bytes 0-{len(payload) - 1}/*")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            self.send_response(206)
            self.send_header("Content-Range", f"bytes 0-{len(payload) - 1}/{len(payload)}")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Short206Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        target = tmp_path / "slice.bin"
        sentinel = b"EXISTING-GOOD-SENTINEL"
        target.write_bytes(sentinel)

        replace_calls: list[tuple[Path, Path]] = []
        orig_replace = os.replace

        def _fail_replace(src, dst):
            replace_calls.append((Path(src), Path(dst)))
            raise OSError(28, "simulated disk full")

        monkeypatch.setattr(os, "replace", _fail_replace)
        for path_seg in ("/unknown_total", "/known_total"):
            with pytest.raises(OSError, match="simulated disk full"):
                MSB._download_range_parallel(
                    [f"http://127.0.0.1:{port}{path_seg}"],
                    start=0,
                    end=0,
                    out_path=target,
                    expect_sig=b"PK\x03\x04",
                )
            assert target.read_bytes() == sentinel
            assert not list(tmp_path.glob("*.tmp"))

        assert len(replace_calls) == 2
        assert all(src.parent == target.parent for src, _dst in replace_calls)

        # Now succeed cleanly via atomic replace
        monkeypatch.setattr(os, "replace", orig_replace)
        n = MSB._download_range_parallel(
            [f"http://127.0.0.1:{port}/known_total"],
            start=0,
            end=0,
            out_path=target,
            expect_sig=b"PK\x03\x04",
        )
        assert n == len(payload)
        assert target.read_bytes() == payload
        assert not list(tmp_path.glob("*.tmp"))
    finally:
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------------------
# 2. Stream Bridge: Corrupt cache quarantine & clean rebuild without deadlock
# ---------------------------------------------------------------------------

def test_corrupt_cache_manifests_and_cd_quarantine_and_rebuild(tmp_path: Path):
    job_dir = tmp_path / "job_corrupt"
    job_dir.mkdir(parents=True)

    # Corrupt zip_cd_cache.json (truncated JSON)
    cd_path = job_dir / "zip_cd_cache.json"
    cd_path.write_text('{"schema": 1, "entries": [{"raw_cdfh_b64": "!!!BAD', encoding="utf-8")
    assert MSB._load_zip_cd_cache(job_dir, "a.zip", 100) is None
    assert not cd_path.exists()
    assert list(job_dir.glob("zip_cd_cache.json.corrupt*.bak"))

    # Corrupt zip_cd_cache.json with valid JSON but corrupt base64/signature entries
    cd_path.write_text(
        json.dumps({"schema": 1, "filename": "a.zip", "file_size": 100, "entries": [{"raw_cdfh_b64": "YWJj"}]}),
        encoding="utf-8",
    )
    assert MSB._load_zip_cd_cache(job_dir, "a.zip", 100) is None
    assert not cd_path.exists()
    assert len(list(job_dir.glob("zip_cd_cache.json.corrupt*.bak"))) >= 2

    # Corrupt extracted_manifest.json
    ext_path = job_dir / "extracted_manifest.json"
    ext_path.write_bytes(b"\x00\x00\x00\x00")
    assert MSB._load_extracted_manifest(job_dir) is None
    assert not ext_path.exists()
    assert list(job_dir.glob("extracted_manifest.json.corrupt*.bak"))

    # Corrupt tracks_manifest.json + corrupt cached audio file in _load_cached_track_hit
    base_dir = tmp_path / "hires_cache"
    cache_ident = "baidu|https://pan.baidu.com/s/test|f1|5000"
    key = MSB._stable_cache_key("", "album.zip", cache_identity=cache_ident)
    jdir = base_dir / key
    edir = jdir / "extracted"
    edir.mkdir(parents=True)
    (jdir / "tracks_manifest.json").write_text("{corrupt json", encoding="utf-8")
    bad_flac = edir / "01. Broken.flac"
    bad_flac.write_bytes(b"<!DOCTYPE html><html>403 Forbidden</html>")

    detail = HiResAlbumDetail(
        site_id="cnhires",
        item_id="corrupt-1",
        title="Album",
        artist="Artist",
        tracks=(HiResTrack(index=1, title="Broken"),),
    )
    hit = MSB._load_cached_track_hit(base_dir, cache_ident, "album.zip", detail, 0)
    assert hit is None
    assert not (jdir / "tracks_manifest.json").exists()
    assert list(jdir.glob("tracks_manifest.json.corrupt*.bak"))
    assert not bad_flac.exists()
    assert list(edir.glob("01. Broken.flac.corrupt*.bak"))


def test_corrupt_cache_read_rebuilds_end_to_end_and_concurrent_no_deadlock(tmp_path: Path, monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    flac_payload = b"fLaC" + b"\x22" * 8192
    zbytes = _make_plain_zip([("01. Rebuild Track.flac", flac_payload)])

    class _RangeSrv(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_GET(self):  # noqa: N802
            rng = self.headers.get("Range", "")
            total = len(zbytes)
            if rng.startswith("bytes="):
                spec = rng[6:]
                if spec.startswith("-"):
                    start = max(0, total - int(spec[1:]))
                    end = total - 1
                else:
                    s_p, e_p = spec.split("-", 1)
                    start = int(s_p)
                    end = min(int(e_p) if e_p else total - 1, total - 1)
                chunk = zbytes[start : end + 1]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                self.send_header("Content-Length", str(len(chunk)))
                self.end_headers()
                self.wfile.write(chunk)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(total))
            self.end_headers()
            self.wfile.write(zbytes)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _RangeSrv)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        staging = tmp_path / "staging"
        detail = HiResAlbumDetail(
            site_id="cnhires",
            item_id="rebuild-1",
            title="Rebuild Album",
            artist="Tester",
            tracks=(HiResTrack(index=1, title="Rebuild Track"),),
            mirrors=(
                HiResNetdiskMirror(
                    platform="baidu",
                    platform_label="百度网盘",
                    url="https://pan.baidu.com/s/1RebuildShare",
                    access_code="1234",
                ),
            ),
        )
        fake_file = SimpleNamespace(name="Rebuild.zip", size=len(zbytes), fid="r1", is_dir=False)
        cache_ident = f"baidu|https://pan.baidu.com/s/1RebuildShare|r1|{len(zbytes)}"
        jdir = staging / MSB._stable_cache_key("", "Rebuild.zip", cache_identity=cache_ident)
        jdir.mkdir(parents=True)
        (jdir / "zip_cd_cache.json").write_text("{CORRUPT", encoding="utf-8")
        (jdir / "tracks_manifest.json").write_text("[CORRUPT", encoding="utf-8")

        monkeypatch.setattr(MSB, "has_netdisk_auth", lambda _s, _p: True)
        monkeypatch.setattr(
            MSB,
            "_resolve_cdn_link_with_mirrors",
            lambda *a, **kw: (f"http://127.0.0.1:{port}/Rebuild.zip", {}, ()),
        )

        # Run resolution concurrently with rolling prune -> zero deadlock, clean rebuild!
        errors: list[BaseException] = []

        def _pruner():
            try:
                for _ in range(10):
                    MSB.prune_hires_rolling_cache(staging, max_bytes=10 * 1024 * 1024)
                    time.sleep(0.005)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        pt = threading.Thread(target=_pruner)
        pt.start()
        res = MSB.resolve_direct_hires_stream(
            detail,
            track_index=0,
            staging_dir=staging,
            list_files_fn=lambda *a, **kw: SimpleNamespace(files=[fake_file]),
        )
        pt.join(timeout=3.0)
        assert not pt.is_alive()
        assert not errors
        assert res["mode"] == "cached_lossless"
        assert Path(str(res["local_path"])).read_bytes() == flac_payload
        # Both corrupt files quarantined AND fresh valid caches rebuilt
        assert list(jdir.glob("zip_cd_cache.json.corrupt*.bak"))
        assert json.loads((jdir / "zip_cd_cache.json").read_text(encoding="utf-8"))["schema"] == 1
        assert json.loads((jdir / "tracks_manifest.json").read_text(encoding="utf-8"))[0]["basename"] == "01. Rebuild Track.flac"
    finally:
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------------------
# 3. CUE Encoding Detection (UTF-8 / GB18030 / Shift-JIS) & Malformed Reject
# ---------------------------------------------------------------------------

def test_cue_encoding_detection_utf8_gb18030_shift_jis_and_malformed(tmp_path: Path):
    cn_cue = (
        'PERFORMER "蔡琴"\n'
        'TITLE "渡口发烧典藏"\n'
        'FILE "album.flac" WAVE\n'
        '  TRACK 01 AUDIO\n'
        '    TITLE "渡口"\n'
        '    INDEX 01 00:00:00\n'
        '  TRACK 02 AUDIO\n'
        '    TITLE "被遗忘的时光"\n'
        '    INDEX 01 04:36:00\n'
    )
    jp_cue = (
        'PERFORMER "宇多田ヒカル"\n'
        'TITLE "初恋・ベスト"\n'
        'FILE "utada.flac" WAVE\n'
        '  TRACK 01 AUDIO\n'
        '    TITLE "オートマティック"\n'
        '    INDEX 01 00:00:00\n'
        '  TRACK 02 AUDIO\n'
        '    TITLE "ファースト・ラヴ"\n'
        '    INDEX 01 05:12:00\n'
    )

    # UTF-8
    txt_u8, enc_u8 = MSB.decode_cue_bytes_detected(cn_cue.encode("utf-8"))
    assert enc_u8 == "utf-8" and "被遗忘的时光" in txt_u8

    # GB18030
    txt_gb, enc_gb = MSB.decode_cue_bytes_detected(cn_cue.encode("gb18030"))
    assert enc_gb == "gb18030" and "渡口发烧典藏" in txt_gb and "被遗忘的时光" in txt_gb

    # Shift-JIS (cp932) — MUST NOT be misdecoded as GB18030!
    txt_sjis, enc_sjis = MSB.decode_cue_bytes_detected(jp_cue.encode("cp932"))
    assert enc_sjis == "shift_jis"
    assert "宇多田ヒカル" in txt_sjis
    assert "オートマティック" in txt_sjis
    assert "ファースト・ラヴ" in txt_sjis

    # expand_extracted_cue_chapters must decode Shift-JIS cleanly
    jp_dir = tmp_path / "jp_album"
    jp_dir.mkdir()
    (jp_dir / "utada.flac").write_bytes(b"fLaC" + b"\x01" * 1024)
    (jp_dir / "utada.cue").write_bytes(jp_cue.encode("cp932"))
    chapters = MSB.expand_extracted_cue_chapters(jp_dir)
    assert len(chapters) == 2
    assert chapters[0]["title"] == "オートマティック"
    assert chapters[1]["title"] == "ファースト・ラヴ"
    assert chapters[0]["performer"] == "宇多田ヒカル"

    # Malformed CUE cases must raise ArchiveParseError(code="malformed_cue")
    for bad_raw in (
        b"",
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x01",
        b'FILE "a.flac" WAVE\n  TRACK 01 AUDIO\n    TITLE "Broken"\n    INDEX 01 XX:YY:ZZ\n',
        b'FILE "a.flac" WAVE\n  TRACK 01 AUDIO\n    TITLE "OutOfRange"\n    INDEX 01 01:75:00\n',
        b'REM COMMENT "No tracks at all"\n',
    ):
        with pytest.raises(MSB.ArchiveParseError) as exc_info:
            MSB.parse_cue_bytes_strict(bad_raw)
        assert exc_info.value.code == "malformed_cue"


def test_inspect_local_archive_or_cue_wrong_password_missing_split_and_embedded_cue(tmp_path: Path):
    from tests.test_cnhifi_baidu_rolling_and_covers import _build_winzip_ae2_zip

    # (a) Wrong password on encrypted ZIP -> ArchiveParseError(code="wrong_password")
    enc_bytes, _ = _build_winzip_ae2_zip([("01. Secret.flac", b"fLaC" + b"Z" * 512, 0)], password="correct-secret-pwd")
    enc_zip = tmp_path / "secret.zip"
    enc_zip.write_bytes(enc_bytes)
    with pytest.raises(MSB.ArchiveParseError) as exc_pwd:
        MSB.inspect_local_archive_or_cue(enc_zip, passwords=("wrong1", "wrong2"))
    assert exc_pwd.value.code == "wrong_password"

    # (b) Missing split volume -> ArchiveParseError(code="missing_split_volume")
    split_dir = tmp_path / "split_case"
    split_dir.mkdir()
    (split_dir / "symphony.part1.rar").write_bytes(b"Rar!\x1a\x07\x00" + b"A" * 64)
    (split_dir / "symphony.part3.rar").write_bytes(b"B" * 64)
    with pytest.raises(MSB.ArchiveParseError) as exc_split:
        MSB.inspect_local_archive_or_cue(split_dir / "symphony.part1.rar")
    assert exc_split.value.code == "missing_split_volume"
    assert "symphony.part2.rar" in exc_split.value.missing_volumes

    # (c) ZIP with embedded Shift-JIS CUE -> detects shift_jis and extracts tracks cleanly
    jp_cue = (
        'PERFORMER "坂本龍一"\n'
        'TITLE "千のナイフ"\n'
        'FILE "knives.flac" WAVE\n'
        '  TRACK 01 AUDIO\n'
        '    TITLE "サウザンド・ナイヴズ"\n'
        '    INDEX 01 00:00:00\n'
        '  TRACK 02 AUDIO\n'
        '    TITLE "アイランド・オブ・ジオメトリー"\n'
        '    INDEX 01 09:35:00\n'
    )
    cue_zip = tmp_path / "jp_cue_album.zip"
    cue_zip.write_bytes(
        _make_plain_zip([("knives.cue", jp_cue.encode("cp932")), ("knives.flac", b"fLaC" + b"\x00" * 512)])
    )
    parsed = MSB.inspect_local_archive_or_cue(cue_zip)
    assert parsed["kind"] == "zip_cue"
    assert parsed["encoding"] == "shift_jis"
    assert len(parsed["tracks"]) == 2
    assert parsed["tracks"][0]["title"] == "サウザンド・ナイヴズ"

    # (d) ZIP with malformed embedded CUE -> ArchiveParseError(code="malformed_cue")
    bad_cue_zip = tmp_path / "bad_cue_album.zip"
    bad_cue_zip.write_bytes(
        _make_plain_zip([("broken.cue", b'FILE "x.flac" WAVE\nTRACK 01 AUDIO\nINDEX 01 BAD:TIME\n'), ("x.flac", b"fLaC1234")])
    )
    with pytest.raises(MSB.ArchiveParseError) as exc_mcue:
        MSB.inspect_local_archive_or_cue(bad_cue_zip)
    assert exc_mcue.value.code == "malformed_cue"


# ---------------------------------------------------------------------------
# 4. Page CNHiFi: Two-Level Generation Cancellation, Retry UI, hideEvent & shutdown
# ---------------------------------------------------------------------------

def test_cnhifi_two_level_generation_tokens_prevent_stale_detail_and_parse_overwrite(tmp_path: Path, monkeypatch):
    _app, page, _host = _make_page_and_host(tmp_path, monkeypatch)
    try:
        spawned: list[tuple[int, int, int, object]] = []

        def _fake_spawn(fn, on_done, *, abandon=False):
            wk = SimpleNamespace(cancel=lambda: None, cancelled=False)
            spawned.append((page._browse_gen, page._detail_gen, page._parse_gen, on_done))
            return wk

        monkeypatch.setattr(page, "_spawn_worker", _fake_spawn)

        # Level 1: category switch bumps _browse_gen even when not logged in
        b0 = page._browse_gen
        page._select_category("dsd")
        assert page._browse_gen > b0

        # Level 2: open Album A -> start ZIP/CUE parse -> switch to Album B before A's parse finishes
        alb_a = HiResAlbumDetail(site_id="cnhires", item_id="A1", title="Album A", artist="Art A")
        alb_b = HiResAlbumDetail(site_id="cnhires", item_id="B2", title="Album B", artist="Art B")
        page.open_album(alb_a)
        d_gen_a = page._detail_gen
        page.inspect_album_archive_or_cue_async(tmp_path / "fake_a.cue", detail=alb_a)
        _bg_a, det_a, par_a, done_parse_a = spawned[-1]
        assert det_a == d_gen_a

        # Switch to Album B -> detail_gen & parse_gen advance!
        page.open_album(alb_b)
        assert page._detail_gen > d_gen_a
        assert page._parse_gen > par_a

        # Deliver stale error OR stale tracks from Album A -> MUST NOT touch Album B or show error banner!
        done_parse_a(None, MSB.ArchiveParseError("wrong_password", "解压密码错误"))
        assert page.detail_view.current_detail().item_id == "B2"
        assert page.parse_error_banner.isHidden()

        done_parse_a(
            {
                "kind": "cue",
                "encoding": "utf-8",
                "tracks": [{"index": 1, "title": "Stale Track A", "duration_sec": 120}],
            },
            None,
        )
        assert page.detail_view.current_detail().item_id == "B2"
        assert len(page.detail_view.current_detail().tracks) == 0
    finally:
        page.shutdown()


def test_cnhifi_parse_failures_surface_actionable_retry_ui_and_recover_on_retry(tmp_path: Path, monkeypatch):
    _app, page, _host = _make_page_and_host(tmp_path, monkeypatch)
    try:
        album = HiResAlbumDetail(site_id="cnhires", item_id="R1", title="Retry Album", artist="Tester")
        page.open_album(album)

        # Case 1: Malformed CUE -> visible retry banner with explicit code & retry button
        cue_file = tmp_path / "album.cue"
        cue_file.write_text('FILE "a.flac" WAVE\nTRACK 01 AUDIO\nINDEX 01 NOT:A:TIME\n', encoding="utf-8")
        page.inspect_album_archive_or_cue_async(cue_file, detail=album)
        assert _wait_until(lambda: not page.parse_error_banner.isHidden(), timeout_s=4.0)
        assert page._last_parse_error_code == "malformed_cue"
        assert "CUE" in page.parse_error_title_lbl.text()
        assert page.retry_parse_btn.isEnabled()

        # Fix the CUE file (using Shift-JIS!) and click the Retry button -> recovers cleanly!
        fixed_jp_cue = (
            'PERFORMER "宇多田ヒカル"\n'
            'TITLE "First Love"\n'
            'FILE "a.flac" WAVE\n'
            '  TRACK 01 AUDIO\n'
            '    TITLE "ファーストラヴ"\n'
            '    INDEX 01 00:00:00\n'
        )
        cue_file.write_bytes(fixed_jp_cue.encode("cp932"))
        page.retry_parse_btn.click()
        assert _wait_until(
            lambda: page.parse_error_banner.isHidden() and len(page.detail_view.current_detail().tracks) == 1,
            timeout_s=4.0,
        )
        assert page.detail_view.current_detail().tracks[0].title == "ファーストラヴ"

        # Case 2: Missing split volume -> explicit retry banner
        split_dir = tmp_path / "split_ui"
        split_dir.mkdir()
        (split_dir / "disc.part1.rar").write_bytes(b"Rar!" + b"1" * 32)
        (split_dir / "disc.part3.rar").write_bytes(b"3" * 32)
        page.inspect_album_archive_or_cue_async(split_dir / "disc.part1.rar", detail=album)
        assert _wait_until(lambda: not page.parse_error_banner.isHidden(), timeout_s=4.0)
        assert page._last_parse_error_code == "missing_split_volume"
        assert "disc.part2.rar" in page.parse_error_msg_lbl.text()

        # Case 3: Wrong password -> explicit retry banner
        from tests.test_cnhifi_baidu_rolling_and_covers import _build_winzip_ae2_zip

        enc_bytes, _ = _build_winzip_ae2_zip([("01. Lock.flac", b"fLaC" + b"K" * 256, 0)], password="right-password")
        enc_zip = tmp_path / "locked.zip"
        enc_zip.write_bytes(enc_bytes)
        page.inspect_album_archive_or_cue_async(enc_zip, detail=album, passwords=("bad-pwd",))
        assert _wait_until(lambda: not page.parse_error_banner.isHidden(), timeout_s=4.0)
        assert page._last_parse_error_code == "wrong_password"
        assert "密码" in page.parse_error_title_lbl.text()
    finally:
        page.shutdown()


def test_cnhifi_hide_event_and_shutdown_cleanup_cancel_workers_and_unbind_theme(tmp_path: Path, monkeypatch):
    from cozone.gui.studio.theme import studio_theme

    app, page, _host = _make_page_and_host(tmp_path, monkeypatch)
    try:
        cancelled_flags: list[str] = []

        def _make_stub_worker(tag: str):
            return SimpleNamespace(
                cancelled=False,
                cancel=lambda t=tag: cancelled_flags.append(t),
            )

        page.show()
        app.processEvents()

        # Attach active workers & active audio proxy
        proxy_stopped = {"count": 0}
        page._audio_proxy = SimpleNamespace(stop=lambda: proxy_stopped.__setitem__("count", proxy_stopped["count"] + 1))
        page._browse_worker = _make_stub_worker("browse")
        page._detail_worker = _make_stub_worker("detail")
        page._parse_worker = _make_stub_worker("parse")
        page._play_worker = _make_stub_worker("play")
        cov_wk = _make_stub_worker("cover")
        page._cover_workers.append(cov_wk)
        page._workers.extend([page._browse_worker, page._detail_worker, page._parse_worker, page._play_worker, cov_wk])
        page._cover_inflight.add("id:1001")

        b_before, d_before, p_before = page._browse_gen, page._detail_gen, page._parse_gen

        # hideEvent MUST cancel page workers & bump generations, while keeping page reusable & proxy alive
        page.hide()
        app.processEvents()
        assert page._browse_gen > b_before
        assert page._detail_gen > d_before
        assert page._parse_gen > p_before
        assert set(cancelled_flags) >= {"browse", "detail", "parse", "play", "cover"}
        assert page._browse_worker is None
        assert page._detail_worker is None
        assert page._parse_worker is None
        assert page._play_worker is None
        assert not page._cover_inflight
        assert page._closed is False
        assert proxy_stopped["count"] == 0

        # shutdown() MUST stop audio proxy, unbind theme, and be idempotent
        theme_calls = {"count": 0}
        orig_apply = page.apply_theme
        monkeypatch.setattr(page, "apply_theme", lambda *a, **kw: (theme_calls.__setitem__("count", theme_calls["count"] + 1), orig_apply(*a, **kw))[1])

        page.shutdown()
        page.shutdown()  # idempotent
        assert page._closed is True
        assert proxy_stopped["count"] == 1
        assert page._audio_proxy is None

        before_th = theme_calls["count"]
        studio_theme.theme_changed.emit("alabaster")
        app.processEvents()
        assert theme_calls["count"] == before_th
    finally:
        page.shutdown()


# ---------------------------------------------------------------------------
# 5. Page CNHiFi: Zero silent except Exception: pass & Zero Hardcoded Hexes
# ---------------------------------------------------------------------------

def test_page_cnhifi_source_has_no_hardcoded_hex_no_silent_except_pass_and_uses_bind_theme():
    from cozone.gui.studio import page_cnhifi as PC

    src = Path(PC.__file__).resolve().read_text(encoding="utf-8-sig")
    tree = ast.parse(src)

    # 1) Must bind via _bind_theme_changed(self, "apply_theme")
    assert "_bind_theme_changed" in src
    assert '_bind_theme_changed(self, "apply_theme")' in src

    # 2) Zero hardcoded #rrggbb hex color literals in page_cnhifi.py
    hex_re = re.compile(r"#[0-9a-fA-F]{6}\b")
    hex_hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if hex_re.search(node.value):
                hex_hits.append(f"line {node.lineno}: {node.value!r}")
    assert not hex_hits, f"Hardcoded hex colors remain in page_cnhifi.py: {hex_hits}"

    # 3) Zero silent `except Exception: pass` blocks in page_cnhifi.py
    silent_excepts: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler):
            is_broad = node.type is None or (isinstance(node.type, ast.Name) and node.type.id == "Exception")
            if is_broad and len(node.body) == 1 and isinstance(node.body[0], ast.Pass):
                silent_excepts.append(node.lineno)
    assert not silent_excepts, f"Silent `except Exception: pass` lines in page_cnhifi.py: {silent_excepts}"


# ---------------------------------------------------------------------------
# 6. 4-Theme Adaptation, WCAG >= 4.5:1 Contrast & 940x620 Responsive Layout
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("theme_name", ["obsidian", "midnight", "alabaster", "paper"])
def test_cnhifi_4theme_wcag_contrast_and_940x620_render(tmp_path: Path, monkeypatch, theme_name: str):
    from PySide6.QtGui import QColor, QImage
    from cozone.gui.studio import page_cnhifi as PC
    from cozone.gui.studio.theme import studio_theme

    app, page, _host = _make_page_and_host(tmp_path, monkeypatch)
    prev_theme = studio_theme.name
    try:
        studio_theme.apply(theme_name, app=app)
        app.processEvents()

        # Verify card text / muted text WCAG >= 4.5:1 on both card and card2 surfaces
        for bg_tok in ("card", "card2"):
            bg_c = QColor(studio_theme.token(bg_tok))
            assert _wcag_contrast(studio_theme.token("text"), bg_c) >= 4.5
            assert _wcag_contrast(studio_theme.token("muted"), bg_c) >= 4.5

        # Verify Hi-Res Spec badges (FLAC 24bit/192kHz, DSD64, WAV, HI-RES) and VIP badge >= 4.5:1
        for spec in ("FLAC 24bit/192kHz", "DSD64", "WAV 24bit/88.2kHz", "HI-RES"):
            fg, bg, _border = PC._themed_spec_badge_colors(spec)
            assert _wcag_contrast(fg, bg) >= 4.5, f"{theme_name} {spec} badge contrast < 4.5"

        vip_fg, vip_bg, _vip_bd = PC._themed_vip_badge_colors()
        assert _wcag_contrast(vip_fg, vip_bg) >= 4.5, f"{theme_name} VIP badge contrast < 4.5"

        # Verify parse error banner contrast >= 4.5:1
        err_fg, err_bg, _err_bd = PC._themed_error_banner_colors()
        assert _wcag_contrast(err_fg, err_bg) >= 4.5, f"{theme_name} error banner contrast < 4.5"

        # Render full page at 940x620 and verify zero clipping & light/dark surface fidelity
        page.resize(940, 620)
        page.show()
        app.processEvents()

        img = QImage(940, 620, QImage.Format_ARGB32)
        img.fill(QColor(studio_theme.token("bg")))
        page.render(img)

        # Sample average luminance across grid area to verify light themes are bright and dark themes are dark
        lum_sum = 0.0
        samples = 0
        for y in range(220, 560, 20):
            for x in range(40, 900, 40):
                px = img.pixelColor(x, y)
                lum_sum += 0.2126 * px.red() + 0.7152 * px.green() + 0.0722 * px.blue()
                samples += 1
        avg_lum = lum_sum / max(1, samples)
        if theme_name in ("alabaster", "paper"):
            assert avg_lum > 170.0, f"{theme_name} grid rendered too dark (avg_lum={avg_lum:.1f})"
        else:
            assert avg_lum < 90.0, f"{theme_name} grid rendered too bright (avg_lum={avg_lum:.1f})"

        # Key interactive widgets must stay inside 940px width (no horizontal overflow clipping)
        for widget in (page.search_input, page.search_btn, page.login_btn, page.netdisk_btn, page.quality_segment):
            geo = widget.geometry()
            top_left = widget.mapTo(page, geo.topLeft() - geo.topLeft())
            assert top_left.x() >= 0
            assert top_left.x() + widget.width() <= 940 + 2, f"{widget} clipped at 940px in {theme_name}"
    finally:
        page.shutdown()
        studio_theme.apply(prev_theme, app=app)


def test_cnhifi_cover_cache_atomic_write_and_corrupt_quarantine(tmp_path: Path, monkeypatch):
    from PySide6.QtGui import QImage, QPixmap
    from PySide6.QtWidgets import QApplication
    from cozone.gui.studio import page_cnhifi as PC

    _app = QApplication.instance() or QApplication([])
    cache = PC._CnHifiCoverCache(tmp_path / "covers")
    url = "https://example.invalid/cover1.png"

    # Build real PNG bytes
    img = QImage(32, 32, QImage.Format_ARGB32)
    img.fill(0xFF336699)
    from PySide6.QtCore import QBuffer, QIODevice

    qbuf = QBuffer()
    qbuf.open(QIODevice.WriteOnly)
    img.save(qbuf, "PNG")
    png_bytes = bytes(qbuf.data())
    pix = QPixmap.fromImage(img)

    # Atomic write via os.replace
    replaces: list[tuple[Path, Path]] = []
    orig_replace = os.replace

    def _spy_replace(src, dst):
        replaces.append((Path(src), Path(dst)))
        return orig_replace(src, dst)

    monkeypatch.setattr(os, "replace", _spy_replace)
    cache.put(url, pix, raw_bytes=png_bytes)
    assert len(replaces) == 1
    assert not list((tmp_path / "covers").glob("*.tmp"))

    # Corrupt non-image HTML bytes on disk must be quarantined by load_disk_bytes / get
    bad_url = "https://example.invalid/bad_cover.png"
    bad_path = cache._disk_path(bad_url)
    assert bad_path is not None
    bad_path.write_bytes(b"<html>404 Not Found</html>")
    assert cache.load_disk_bytes(bad_url) == b""
    assert not bad_path.exists()
    assert list((tmp_path / "covers").glob("*.corrupt*.bak"))
