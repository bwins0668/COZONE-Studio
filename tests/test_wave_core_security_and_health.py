"""Offline regression & feature tests for Wave 1: Core Infra, Security/SSRF, SQLite & Control Center."""
from __future__ import annotations

import ast
import concurrent.futures
import http.cookiejar
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import struct
import threading
import time
from types import SimpleNamespace
import zipfile

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, QObject, QSize, Qt, SIGNAL
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication, QLineEdit

from cozone.core import (
    cinema_metadata,
    config_backup,
    data_migration,
    db_diag,
    diagnostics,
    openalex_provider,
    router,
    settings as settings_mod,
    web_share_scraper,
)
from cozone.core.library import Library
from cozone.core.models import TaskOptions, TaskSpec
from cozone.core.music_library_store import MusicLibraryStore
from cozone.core.netdisk_search_models import NetdiskSource
from cozone.core.netdisk_search_store import NetdiskSourceStore
from cozone.core.resource_models import ResourceHit, ResourceSource
from cozone.core.resource_store import ResourceStore
from cozone.core.settings import Settings
from cozone.core.share_probe import VALIDITY_VALID, ShareProbeResult
from cozone.engines import base as engine_base
from cozone.gui import qthreads as QT
from cozone.gui import viewer_media
from cozone.gui.login_dialog import ManualLoginDialog, probe_js
from cozone.gui.resource_sources_dialog import ResourceSourcesDialog
from cozone.gui.studio import app_update_dialog, page_control_center
from cozone.gui.studio.accounts_overlay import AccountsDialog
from cozone.gui.studio.engine_host import StudioHost
from cozone.gui.studio.netdisk_sources_dialog import NetdiskSourcesDialog
from cozone.gui.studio.page_control_center import ControlCenterPage
from cozone.gui.studio.theme import studio_theme
from cozone.gui.studio.web_scrape_dialog import WebScrapePickerDialog
from tests import qt_helpers


@pytest.fixture(scope="module")
def qapp(request) -> QApplication:
    return qt_helpers.qapp(request)


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    appdata = tmp_path / "appdata"
    localappdata = tmp_path / "localappdata"
    home = tmp_path / "home"
    temp = tmp_path / "temp"
    for folder in (appdata, localappdata, home, temp):
        folder.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.setenv("LOCALAPPDATA", str(localappdata))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TEMP", str(temp))
    monkeypatch.setenv("TMP", str(temp))
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    monkeypatch.setattr(page_control_center.autostart, "set_enabled", lambda *_a, **_k: True)
    root = appdata / "COZONE"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _make_tiff_bytes(orientation: int, *, endian: str = "<") -> bytes:
    header = (b"II" if endian == "<" else b"MM") + struct.pack(endian + "HI", 42, 8)
    ifd = struct.pack(endian + "H", 1) + struct.pack(endian + "HHIHH", 0x0112, 3, 1, orientation, 0)
    next_ifd = struct.pack(endian + "I", 0)
    return header + ifd + next_ifd


def _make_jpeg_with_exif(path: Path, width: int, height: int, orientation: int) -> Path:
    img = QImage(width, height, QImage.Format_RGB32)
    img.fill(QColor("#aa2222"))
    assert img.save(str(path), "JPEG", 90)
    raw = path.read_bytes()
    assert raw[:2] == b"\xff\xd8"
    app1_payload = b"Exif\x00\x00" + _make_tiff_bytes(orientation, endian=">")
    app1 = b"\xff\xe1" + struct.pack(">H", len(app1_payload) + 2) + app1_payload
    path.write_bytes(raw[:2] + app1 + raw[2:])
    return path


def _make_webp_with_exif(path: Path, orientation: int, *, with_exif_prefix: bool = False) -> Path:
    tiff = _make_tiff_bytes(orientation, endian="<")
    exif_payload = (b"Exif\x00\x00" + tiff) if with_exif_prefix else tiff
    pad = b"\x00" if (len(exif_payload) & 1) else b""
    vp8x_chunk = b"VP8X" + struct.pack("<I", 10) + b"\x08" + b"\x00" * 9
    exif_chunk = b"EXIF" + struct.pack("<I", len(exif_payload)) + exif_payload + pad
    body = b"WEBP" + vp8x_chunk + exif_chunk
    riff = b"RIFF" + struct.pack("<I", len(body)) + body
    path.write_bytes(riff)
    return path


# ====================================================================== A.1 viewer_media EXIF
def test_viewer_media_pure_python_exif_parser_jpeg_tiff_webp(qapp: QApplication, tmp_path: Path) -> None:
    # AST check: worker-thread unsafe QImageReader.transformation() must be completely absent
    src_text = Path(viewer_media.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src_text)
    called_attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    assert "transformation" not in called_attrs

    for ori in (5, 6, 7, 8):
        p = _make_jpeg_with_exif(tmp_path / f"jpg_{ori}.jpg", 200, 100, ori)
        assert viewer_media._is_exif_rotated_90(str(p)) is True
    for ori in (1, 2, 3, 4):
        p = _make_jpeg_with_exif(tmp_path / f"jpg_{ori}.jpg", 200, 100, ori)
        assert viewer_media._is_exif_rotated_90(str(p)) is False

    rot_jpg = _make_jpeg_with_exif(tmp_path / "rot6_fit.jpg", 400, 200, 6)
    img, native, shown, err = viewer_media.read_image_fit(str(rot_jpg), QSize(100, 100))
    assert err == "" and img is not None and not native
    assert shown == QSize(200, 400)
    assert img.size() == QSize(50, 100)

    # TIFF little-endian & big-endian
    tiff_le_rot = tmp_path / "le_6.tif"
    tiff_le_rot.write_bytes(_make_tiff_bytes(6, endian="<"))
    assert viewer_media._is_exif_rotated_90(str(tiff_le_rot)) is True

    tiff_be_rot = tmp_path / "be_8.tif"
    tiff_be_rot.write_bytes(_make_tiff_bytes(8, endian=">"))
    assert viewer_media._is_exif_rotated_90(str(tiff_be_rot)) is True

    tiff_norm = tmp_path / "le_1.tif"
    tiff_norm.write_bytes(_make_tiff_bytes(1, endian="<"))
    assert viewer_media._is_exif_rotated_90(str(tiff_norm)) is False

    # WebP EXIF chunk (both raw TIFF and Exif\0\0 prefixed)
    webp1 = _make_webp_with_exif(tmp_path / "w6.webp", 6, with_exif_prefix=False)
    webp2 = _make_webp_with_exif(tmp_path / "w7.webp", 7, with_exif_prefix=True)
    webp3 = _make_webp_with_exif(tmp_path / "w1.webp", 1, with_exif_prefix=True)
    assert viewer_media._is_exif_rotated_90(str(webp1)) is True
    assert viewer_media._is_exif_rotated_90(str(webp2)) is True
    assert viewer_media._is_exif_rotated_90(str(webp3)) is False

    assert viewer_media._is_exif_rotated_90(str(tmp_path / "missing.jpg")) is False


# ====================================================================== A.2 router SSRF & trust_env
def test_router_unsafe_redirect_target_and_session_trust_env(monkeypatch: pytest.MonkeyPatch) -> None:
    unsafe_urls = [
        "http://@example.com/a",
        "https://:@example.com/a",
        "http://user@example.com/a",
        "http://2130706433/admin",       # 127.0.0.1 decimal
        "http://0x7f000001/admin",       # 127.0.0.1 hex
        "http://0177.0.0.1/admin",       # 127.0.0.1 octal
        "http://127.1/admin",            # 127.0.0.1 short IPv4
        "http://10.1/internal",          # 10.0.0.1 short IPv4
        "http://0/zero",                 # 0.0.0.0
        "http://[::ffff:127.0.0.1]/x",   # IPv4-mapped loopback
        "http://sub.localhost/x",
        "file:///etc/passwd",
    ]
    for u in unsafe_urls:
        assert router._is_unsafe_redirect_target(u) is True, u

    assert router._is_unsafe_redirect_target("https://example.com/path") is False
    assert router._is_unsafe_redirect_target("https://1.1.1.1/ok") is False
    assert router._is_unsafe_redirect_target("https://ssrf-redirect-check.example/hop-start") is False
    assert router._is_unsafe_redirect_target("https://ssrf-redirect-check-0.example/hop") is False
    assert router._is_unsafe_redirect_target("https://ssrf-redirect-check-1.example/hop") is False

    # Short-URL expansion uses Session with trust_env = False and closes cleanly
    import requests

    events: list[tuple[str, object]] = []

    class _FakeResp:
        status_code = 302
        headers = {"Location": "https://www.bilibili.com/video/BV1xx411c7mD"}

        def close(self) -> None:
            events.append(("resp_close", True))

    class _FakeSession:
        def __init__(self) -> None:
            self.trust_env = True
            events.append(("init", self))

        def get(self, url, **kw):
            events.append(("get", (url, self.trust_env, kw.get("allow_redirects"))))
            return _FakeResp()

        def close(self) -> None:
            events.append(("sess_close", True))

    monkeypatch.setattr(requests, "Session", _FakeSession)
    out = router.resolve_short("https://b23.tv/demo123")
    assert out == "https://www.bilibili.com/video/BV1xx411c7mD"
    assert ("get", ("https://b23.tv/demo123", False, False)) in events
    assert ("resp_close", True) in events
    assert ("sess_close", True) in events


# ====================================================================== A.3 web_share_scraper
def test_web_share_scraper_redirect_dns_ssrf_charset_and_probe_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    import requests

    # 1. DNS resolving to private / loopback IP is blocked
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", int(port or 80)))],
    )
    assert web_share_scraper._resolves_to_unsafe_ip("https://rebind.example.org/p") is True
    res_dns = web_share_scraper.scrape_webpage_shares("https://rebind.example.org/p", probe_live=False)
    assert "拒绝" in res_dns.error or "内网" in res_dns.error

    # gaierror handled cleanly (returns False)
    def _raise_gai(*_a, **_k):
        raise socket.gaierror("offline")

    monkeypatch.setattr(socket, "getaddrinfo", _raise_gai)
    assert web_share_scraper._resolves_to_unsafe_ip("https://unresolvable.example.org/") is False

    # Public IP allowed
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port or 443)))],
    )
    assert web_share_scraper._resolves_to_unsafe_ip("https://public.example.org/") is False

    # 2. Manual redirect loop blocks hop to private IP + verifies trust_env=False + closes session
    seen_trust_env: list[bool] = []
    closed_sessions: list[bool] = []

    class _FakeResp:
        def __init__(self, status: int, headers: dict, body: bytes = b"") -> None:
            self.status_code = status
            self.headers = headers
            self._body = body
            self._closed = False

        @property
        def apparent_encoding(self):
            raise AssertionError("apparent_encoding must never be read after close")

        def iter_content(self, chunk_size=32768):
            if self._body:
                yield self._body

        def close(self) -> None:
            self._closed = True

    gbk_html = (
        '<html><head><meta charset="gbk"><title>中文归档页</title></head>'
        '<body><p>网盘分享：https://pan.baidu.com/s/1GbkShare01 提取码：abcd</p></body></html>'
    ).encode("gbk")

    routes = {
        "https://public.example.org/ssrf-hop": _FakeResp(302, {"Location": "http://127.0.0.1/secret"}),
        "https://public.example.org/ok-hop": _FakeResp(302, {"Location": "https://public.example.org/gbk-page"}),
        "https://public.example.org/gbk-page": _FakeResp(200, {"Content-Type": "text/html"}, gbk_html),
    }

    class _FakeSession:
        def __init__(self) -> None:
            self.trust_env = True

        def get(self, url, **kw):
            assert kw.get("allow_redirects") is False
            seen_trust_env.append(self.trust_env)
            return routes[url]

        def close(self) -> None:
            closed_sessions.append(True)

    monkeypatch.setattr(requests, "Session", _FakeSession)

    ssrf_res = web_share_scraper.scrape_webpage_shares("https://public.example.org/ssrf-hop", probe_live=False)
    assert "拒绝" in ssrf_res.error or "内网" in ssrf_res.error

    ok_res = web_share_scraper.scrape_webpage_shares("https://public.example.org/ok-hop", probe_live=False)
    assert ok_res.error == ""
    assert ok_res.page_title == "中文归档页"
    assert len(ok_res.items) == 1
    assert ok_res.items[0].access_code == "abcd"
    assert seen_trust_env and all(v is False for v in seen_trust_env)
    assert len(closed_sessions) == 2

    # 3. Hung probe thread times out cleanly without blocking caller
    release_hung = threading.Event()

    def _hung_probe(u: str) -> ShareProbeResult:
        if "SlowOne" in u:
            release_hung.wait(5.0)
        return ShareProbeResult(key=u, platform="baidu", url=u, validity=VALIDITY_VALID, title="Fast")

    html = (
        "<p>https://pan.baidu.com/s/1FastOne001 提取码：1111</p>"
        "<p>https://pan.baidu.com/s/1SlowOne002 提取码：2222</p>"
    )
    t0 = time.monotonic()
    timed_res = web_share_scraper.scrape_webpage_shares_from_html(html, probe_fn=_hung_probe, timeout=0.15)
    elapsed = time.monotonic() - t0
    release_hung.set()
    assert elapsed < 2.0, f"should not block on hung probe thread, took {elapsed:.2f}s"
    assert len(timed_res.items) == 2


# ====================================================================== A.4 cinema_metadata & openalex_provider
def test_cinema_metadata_and_openalex_use_trust_env_false_session(monkeypatch: pytest.MonkeyPatch) -> None:
    import requests

    seen_cinema: list[bool] = []

    class _CinemaResp:
        status_code = 200

        def json(self):
            return {
                "list": [
                    {
                        "air_date": "2024-01-01",
                        "rating": {"score": 8.6},
                        "images": {"large": "https://img.example.org/a.jpg"},
                        "summary": "科幻故事简介",
                    }
                ]
            }

    class _CinemaSess:
        def __init__(self) -> None:
            self.trust_env = True

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def get(self, url, **_kw):
            seen_cinema.append(self.trust_env)
            return _CinemaResp()

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(cinema_metadata.requests, "Session", _CinemaSess)
    meta = cinema_metadata.fetch_open_cinema_metadata("星际探索测试片名")
    assert meta is not None and meta.rating == "8.6"
    assert seen_cinema == [False]

    # OpenAlex _range_probe
    seen_oa: list[bool] = []

    class _OaResp:
        status_code = 206
        headers = {"Content-Type": "application/pdf", "Content-Range": "bytes 0-4095/131072"}

        def iter_content(self, _n):
            yield b"%PDF-1.7\nbody"

        def close(self) -> None:
            pass

    class _OaSess:
        def __init__(self) -> None:
            self.trust_env = True

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def get(self, url, **_kw):
            seen_oa.append(self.trust_env)
            return _OaResp()

    monkeypatch.setattr(requests, "Session", _OaSess)
    size = openalex_provider._range_probe("https://books.example.org/open.pdf", timeout=5.0)
    assert size == 131072
    assert seen_oa == [False]


# ====================================================================== A.5 engines/base.py
def test_base_make_session_trust_env_and_load_cookiejar_domain_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    future = int(time.time() + 86400 * 30)
    ck_file = tmp_path / "multi_cookies.txt"
    ck_file.write_text(
        "\n".join(
            [
                "# Netscape HTTP Cookie File",
                f".baidu.com\tTRUE\t/\tTRUE\t{future}\tBDUSS\tbaidu_secret",
                f".quark.cn\tTRUE\t/\tTRUE\t{future}\t__pus\tquark_secret",
                f"127.0.0.1\tFALSE\t/\tFALSE\t{future}\tLOCAL_TEST\tloopback_ok",
                f"localhost\tFALSE\t/\tFALSE\t{future}\tLOCAL_HOST\tlocalhost_ok",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    spec = TaskSpec(
        url="https://pan.baidu.com/s/1abc",
        platform="baidu",
        kind="single",
        out_dir=str(tmp_path),
        cookies={"file": str(ck_file)},
        options=TaskOptions(),
    )
    jar = engine_base.load_cookiejar(spec)
    assert jar is not None
    names = {c.name for c in jar}
    assert {"BDUSS", "__pus", "LOCAL_TEST", "LOCAL_HOST"} <= names

    # Explicit platform helper still isolates multi-site jars strictly to SESSION_DOMAINS + loopback
    scoped = engine_base._filter_cookiejar_for_platform(engine_base.load_cookiejar(spec), spec)
    scoped_names = {c.name for c in scoped}
    assert "BDUSS" in scoped_names
    assert "LOCAL_TEST" in scoped_names and "LOCAL_HOST" in scoped_names
    assert "__pus" not in scoped_names

    # Raw dict stays unfiltered for backward compatibility
    raw_jar = engine_base.load_cookiejar({"file": str(ck_file)})
    assert raw_jar is not None
    assert {"BDUSS", "__pus", "LOCAL_TEST", "LOCAL_HOST"} <= {c.name for c in raw_jar}

    # make_session sets trust_env = False and CookieJar scopes headers per target host
    import requests as _req

    sess = engine_base.make_session(spec)
    try:
        assert sess.trust_env is False
        baidu_hdr = sess.prepare_request(_req.Request("GET", "https://pan.baidu.com/api")).headers.get("Cookie", "")
        assert "BDUSS=baidu_secret" in baidu_hdr
        assert "__pus=" not in baidu_hdr
    finally:
        sess.close()

    # Browser extraction also domain-filtered when spec has known platform
    import yt_dlp.cookies as ytdlp_cookies

    def _fake_browser(_browser):
        bj = http.cookiejar.MozillaCookieJar()
        bj._really_load(ck_file.open("r", encoding="utf-8"), str(ck_file), ignore_discard=True, ignore_expires=True)
        return bj

    monkeypatch.setattr(ytdlp_cookies, "extract_cookies_from_browser", _fake_browser)
    bspec = TaskSpec(
        url="https://pan.quark.cn/s/1abc",
        platform="quark",
        kind="single",
        out_dir=str(tmp_path),
        cookies={"browser": "firefox"},
        options=TaskOptions(),
    )
    bjar = engine_base.load_cookiejar(bspec)
    assert bjar is not None
    bnames = {c.name for c in bjar}
    assert "__pus" in bnames and "BDUSS" not in bnames


# ====================================================================== A.6 login_dialog & QObject.connect
def test_login_dialog_aliyun_probe_host_guard_and_password_echo_mode(
    qapp: QApplication, isolated_env: Path
) -> None:
    js = probe_js("aliyun")
    assert "aliyundrive\\.com|alipan\\.com" in js
    assert "127.0.0.1" in js and "localhost" in js

    dlg = ManualLoginDialog("aliyun", settings=Settings())
    try:
        assert dlg.token_edit.echoMode() == QLineEdit.Password
        assert hasattr(dlg, "token_toggle_btn")
        dlg.token_toggle_btn.setChecked(True)
        assert dlg.token_edit.echoMode() == QLineEdit.Normal
        assert dlg.token_toggle_btn.text() == "隐藏"
        dlg.token_toggle_btn.setChecked(False)
        assert dlg.token_edit.echoMode() == QLineEdit.Password
        assert dlg.token_toggle_btn.text() == "显示"

        tok = "r" * 32
        dlg.token_edit.setText(tok)
        assert dlg.apply_token() is True
    finally:
        dlg.close()
        dlg.deleteLater()
        qapp.processEvents()


def test_qobject_queued_connect_auto_disconnects_on_destroy(qapp: QApplication) -> None:
    called: list[object] = []
    receiver = QObject()
    gate = threading.Event()
    w = QT.FnWorker(lambda _stop: (gate.wait(2.0), "payload")[1])
    QObject.connect(
        w,
        SIGNAL("done(PyObject,PyObject)"),
        receiver,
        lambda res, err: called.append((res, err)),
        Qt.QueuedConnection,
    )
    receiver.deleteLater()
    qapp.sendPostedEvents(None, QEvent.DeferredDelete)
    w.start()
    gate.set()
    w.wait(2000)
    qapp.processEvents()
    assert called == []


# ====================================================================== A.7 SQLite resilience
def test_library_multithread_close_busy_timeout_and_backup(tmp_path: Path) -> None:
    db_dir = tmp_path / "lib_dir"
    db_path = db_dir / "library.db"
    lib = Library(db_path)
    busy_vals: list[int] = []

    def _worker_read() -> None:
        row = lib._conn().execute("PRAGMA busy_timeout").fetchone()
        busy_vals.append(int(row[0]))
        lib.stats()

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        futs = [ex.submit(_worker_read) for _ in range(4)]
        for f in futs:
            f.result()

    assert busy_vals and all(v == 5000 for v in busy_vals)
    assert len(lib._connections) >= 2

    bak = lib.backup(tmp_path / "lib_backup.db")
    assert bak.is_file()

    # close_all() from main thread must close ALL worker connections so rmtree succeeds on Windows
    lib.close_all()
    assert len(lib._connections) == 0
    shutil.rmtree(db_dir)
    assert not db_dir.exists()


def test_data_migration_uses_sqlite_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen_timeouts: list[float | None] = []
    real_connect = sqlite3.connect

    def _spy_connect(*args, **kwargs):
        seen_timeouts.append(kwargs.get("timeout"))
        return real_connect(*args, **kwargs)

    src_db = tmp_path / "src.db"
    with real_connect(src_db) as conn:
        conn.execute("CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT)")
        conn.execute("INSERT INTO kv VALUES ('p', ?)", (str(tmp_path / "old" / "item"),))
        conn.commit()

    dst_db = tmp_path / "dst.db"
    monkeypatch.setattr(data_migration.sqlite3, "connect", _spy_connect)
    data_migration._copy_database(src_db, dst_db)
    changed = data_migration._rewrite_database(dst_db, tmp_path / "old", tmp_path / "new")
    assert changed is True
    assert len(seen_timeouts) == 3
    assert all(t == 10.0 for t in seen_timeouts)


def test_resource_store_creates_parent_wal_busy_timeout_and_deferred_reads(tmp_path: Path) -> None:
    db_path = tmp_path / "deep" / "nested" / "resource_results.sqlite3"
    store = ResourceStore(db_path)
    src = ResourceSource(
        id="src1",
        name="Demo Source",
        search_url="https://example.org/search?q={keyword}",
        enabled=True,
    )
    store.save_sources([src])
    store.save_favorites(
        [
            ResourceHit(
                source_id="src1",
                title="Linux ISO",
                magnet="magnet:?xt=urn:btih:" + "a" * 40,
                source_name="Demo Source",
            )
        ]
    )

    # Verify WAL mode & busy_timeout
    with store._connection(write=False) as db:
        assert str(db.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
        assert int(db.execute("PRAGMA busy_timeout").fetchone()[0]) == 5000

    # Concurrent read with deferred transaction MUST NOT block when another connection holds BEGIN IMMEDIATE
    writer = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
    try:
        writer.execute("BEGIN IMMEDIATE")
        t0 = time.monotonic()
        favs = store.favorites()
        sources = store.sources()
        elapsed = time.monotonic() - t0
        assert elapsed < 1.0
        assert len(favs) == 1 and favs[0].title == "Linux ISO"
        assert len(sources) == 1 and sources[0].id == "src1"
        writer.execute("ROLLBACK")
    finally:
        writer.close()
        store.close()


# ====================================================================== A.8 lifecycle, db_diag FIFO, diagnostics NEVER
def test_db_diag_fifo_eviction_always_masks_newest_secret() -> None:
    db_diag.forget_secrets()
    try:
        for i in range(db_diag._MAX_SECRETS):
            db_diag.register_secret(f"old_secret_{i:03d}")
        assert "old_secret_000" not in db_diag.scrub("leak old_secret_000 here")

        # Registering a 33rd secret evicts old_secret_000 and masks the new secret
        db_diag.register_secret("brand_new_secret_999")
        assert "brand_new_secret_999" not in db_diag.scrub("leak brand_new_secret_999 here")
        assert "old_secret_000" in db_diag.scrub("old_secret_000 evicted")
        assert "old_secret_001" not in db_diag.scrub("old_secret_001 kept")
    finally:
        db_diag.forget_secrets()


def test_diagnostics_never_names_and_suffixes() -> None:
    assert "browser_bridge.json" in diagnostics.NEVER_NAMES
    assert ".dpapi" in diagnostics.NEVER_SUFFIXES
    assert ".meta.json" in diagnostics.NEVER_SUFFIXES
    for name in ("browser_bridge.json", "proxy/subscriptions.dpapi", "cookies/bilibili.meta.json"):
        assert diagnostics.never_bundled(name) is True


def test_dialogs_done_cancels_and_releases_workers_and_app_update_uses_qthreads(
    qapp: QApplication, isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # app_update_dialog must not have private _ORPHANS
    assert not hasattr(app_update_dialog, "_ORPHANS")

    gate = threading.Event()

    # 1. WebScrapePickerDialog done(0) cancels & releases worker
    dlg_ws = WebScrapePickerDialog(
        "https://example.org/p",
        scrape_fn=lambda *_a, **_k: (gate.wait(2.0), None)[1],
    )
    dlg_ws.done(0)
    assert dlg_ws._closed is True and dlg_ws._worker is None
    dlg_ws.deleteLater()

    # 2. AccountsDialog done(0) cancels & releases check workers
    host = StudioHost(Settings(out_dir=str(isolated_env / "dl"), auto_update_kernel=False))
    host.set_paused(True)
    dlg_acc = AccountsDialog(host)
    monkeypatch.setattr("cozone.gui.studio.accounts_overlay.CK.check_login", lambda *_a: gate.wait(2.0))
    dlg_acc._check_one("bilibili")
    assert len(dlg_acc._check_workers) == 1
    dlg_acc.done(0)
    assert dlg_acc._closed is True and dlg_acc._check_workers == []
    dlg_acc.deleteLater()

    # 3. NetdiskSourcesDialog done(0) cancels & releases workers
    nd_store = NetdiskSourceStore(isolated_env)
    nd_store.save([NetdiskSource(id="nd1", name="Test", kind="pansou_api", endpoint="https://example.org/api")])
    dlg_nd = NetdiskSourcesDialog(nd_store)
    monkeypatch.setattr(
        "cozone.gui.studio.netdisk_sources_dialog.search_netdisk_sources",
        lambda *_a, **_k: (gate.wait(2.0), ([], {}))[1],
    )
    dlg_nd._test_current_source()
    assert len(dlg_nd._workers) == 1
    dlg_nd.done(0)
    assert dlg_nd._shut is True and len(dlg_nd._workers) == 0
    dlg_nd.deleteLater()

    # 4. ResourceSourcesDialog done(0) cancels & releases workers
    rs = ResourceSource(id="r1", name="R1", search_url="https://example.org/?q={keyword}", enabled=True)
    dlg_rs = ResourceSourcesDialog([rs])
    monkeypatch.setattr(
        "cozone.core.bt_source_health.probe_bt_sources",
        lambda *_a, **_k: (gate.wait(2.0), {})[1],
    )
    dlg_rs._probe_direct_sources()
    assert len(dlg_rs._workers) == 1
    dlg_rs.done(0)
    assert dlg_rs._shut is True and len(dlg_rs._workers) == 0
    dlg_rs.deleteLater()

    gate.set()
    assert QT.wait_orphans(5000) is True
    host.shutdown()
    qapp.processEvents()


# ====================================================================== B.1 Config Capsule Sanitization, Preview & Rollback
def test_config_backup_machine_path_redaction_atomic_write_and_pre_restore_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "src_machine"
    src.mkdir()
    (src / "settings.json").write_text(
        json.dumps(
            {
                "theme": "paper",
                "out_dir": r"C:\Users\AliceSecret\Downloads\COZONE",
                "bt_dir": r"D:\AlicePrivateBT",
                "max_tasks": 6,
            }
        ),
        encoding="utf-8",
    )
    (src / "automation_rules.json").write_text(
        json.dumps(
            {
                "rules": [
                    {
                        "id": "r1",
                        "name": "Move",
                        "action": "categorize_move",
                        "target_dir": r"C:\Users\AliceSecret\Archive",
                        "webhook_url": "https://hooks.example.org/cb?token=SECRET_TOK",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    (src / "library_playback.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "items": {
                    r"C:\Users\AliceSecret\Downloads\COZONE\clip01.mp4": {
                        "position_ms": 42000,
                        "duration_ms": 120000,
                        "file_path": r"C:\Users\AliceSecret\Downloads\COZONE\clip01.mp4",
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    bundle = config_backup.export_config_bundle(src, include_sensitive=False)
    serialized = json.dumps(bundle, ensure_ascii=False)
    assert "AliceSecret" not in serialized
    assert "AlicePrivateBT" not in serialized
    assert "SECRET_TOK" not in serialized
    assert "out_dir" not in bundle["files"]["settings.json"]
    assert "bt_dir" not in bundle["files"]["settings.json"]
    assert bundle["files"]["automation_rules.json"]["rules"][0]["target_dir"] == ""
    assert "clip01.mp4" in bundle["files"]["library_playback.json"]["items"]

    # Import preserves destination machine's non-empty out_dir & bt_dir by default
    dst = tmp_path / "dst_machine"
    dst.mkdir()
    (dst / "settings.json").write_text(
        json.dumps({"out_dir": r"E:\BobDownloads", "bt_dir": r"E:\BobBT", "theme": "dark"}),
        encoding="utf-8",
    )
    incoming_with_paths = {
        "schema": 3,
        "app": "COZONE",
        "files": {
            "settings.json": {
                "theme": "paper",
                "out_dir": r"C:\Users\Other\DL",
                "bt_dir": r"C:\Users\Other\BT",
            }
        },
    }
    config_backup.import_config_bundle(incoming_with_paths, dst)
    merged = json.loads((dst / "settings.json").read_text(encoding="utf-8"))
    assert merged["out_dir"] == r"E:\BobDownloads"
    assert merged["bt_dir"] == r"E:\BobBT"
    assert merged["theme"] == "paper"
    # _write_json routed through durable.atomic_write_text(keep_bak=0) leaves .bak and zero .tmp
    assert (dst / "settings.json.bak").is_file()
    assert list(dst.glob("*.tmp")) == []

    # Explicit overwrite_local_paths=True applies incoming local paths
    config_backup.import_config_bundle(incoming_with_paths, dst, overwrite_local_paths=True)
    overwritten = json.loads((dst / "settings.json").read_text(encoding="utf-8"))
    assert overwritten["out_dir"] == r"C:\Users\Other\DL"
    assert overwritten["bt_dir"] == r"C:\Users\Other\BT"

    # Pre-restore automatic backup creation, pruning (keep=3) & latest lookup
    created: list[Path] = []
    for _ in range(4):
        created.append(config_backup.create_pre_restore_backup(dst, keep=3))
        time.sleep(0.02)
    kept_zips = list((dst / "backups").glob("pre-restore-*.zip"))
    assert len(kept_zips) == 3
    assert config_backup.latest_pre_restore_backup(dst) == created[-1]

    # _import_music_library_state routes through MusicLibraryStore._run_locked & rolls back cleanly
    called_run_locked: list[bool] = []
    orig_run_locked = MusicLibraryStore._run_locked

    def _spy_run_locked(self, fn):
        called_run_locked.append(True)
        return orig_run_locked(self, fn)

    monkeypatch.setattr(MusicLibraryStore, "_run_locked", _spy_run_locked)
    config_backup._import_music_library_state(
        dst,
        {
            "prefs": {"preferred_quality_v086": "hires"},
            "favorites": [{"track_id": "wy:100", "title": "Song", "artist": "Art"}],
        },
    )
    assert called_run_locked == [True]


def test_control_center_restore_preview_cancel_rollback_and_theme_icon_guard(
    qapp: QApplication, isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prev_theme = (
        studio_theme.preference or studio_theme.name,
        studio_theme.accent_key,
        studio_theme.density,
        studio_theme.scale_pct,
        studio_theme.reduced_motion,
        studio_theme.motion_feel,
    )
    monkeypatch.setattr(settings_mod, "app_dir", lambda: isolated_env)
    (isolated_env / "settings.json").write_text(
        json.dumps({"theme": "dark", "max_tasks": 3, "out_dir": str(isolated_env / "dl")}),
        encoding="utf-8",
    )
    src_cap_dir = isolated_env.parent / "incoming_src"
    src_cap_dir.mkdir()
    (src_cap_dir / "settings.json").write_text(json.dumps({"theme": "paper", "max_tasks": 9}), encoding="utf-8")
    cap_zip = isolated_env.parent / "incoming.zip"
    config_backup.export_migration_capsule(cap_zip, base_dir=src_cap_dir)

    host = StudioHost(Settings(out_dir=str(isolated_env / "dl"), theme="dark", max_tasks=3, auto_update_kernel=False))
    host.set_paused(True)
    page = ControlCenterPage(host)
    try:
        assert page.rollback_cfg_btn.isEnabled() is False

        # 1. Declining preview confirm leaves profile untouched & creates no pre-restore backup
        preview_prompts: list[tuple[str, str]] = []

        def _decline(_parent, title, body, **_kw):
            preview_prompts.append((title, body))
            return False

        monkeypatch.setattr(page_control_center, "studio_confirm", _decline)
        assert page.import_config_capsule(cap_zip) == {}
        assert preview_prompts and "来源版本" in preview_prompts[0][1] and "常规设置" in preview_prompts[0][1]
        assert host.s.max_tasks == 3
        assert config_backup.latest_pre_restore_backup(isolated_env) is None

        # 2. Accepting preview confirm creates pre-restore snapshot, imports, and enables rollback
        monkeypatch.setattr(page_control_center, "studio_confirm", lambda *_a, **_k: True)
        restored = page.import_config_capsule(cap_zip)
        assert "settings.json" in restored
        assert host.s.max_tasks == 9 and host.s.theme == "paper"
        assert config_backup.latest_pre_restore_backup(isolated_env) is not None
        assert page.rollback_cfg_btn.isEnabled() is True

        # 3. Rollback restores previous dark / max_tasks=3 config
        rolled = page.rollback_last_config_restore(confirm=True)
        assert "settings.json" in rolled
        assert host.s.max_tasks == 3 and host.s.theme == "dark"

        # 4. Theme switch updates search_box leading icon; shutdown guards _on_cleanup_scanned
        studio_theme.apply("paper")
        assert page._search_icon_action is not None
        page.shutdown()
        page._on_cleanup_scanned(SimpleNamespace(total_bytes=123, categories=[]), None)
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        host.shutdown()
        qapp.processEvents()
        qt_helpers.flush_deferred_deletes()
        studio_theme.apply(
            prev_theme[0],
            accent=prev_theme[1],
            density=prev_theme[2],
            scale=prev_theme[3],
            reduced_motion=prev_theme[4],
            motion_feel=prev_theme[5],
        )


# ====================================================================== B.2 6-SQLite Subsystem Health & WAL Checkpoint
def test_subsystem_health_matrix_diagnostics_bundle_and_control_center_wal_checkpoint(
    qapp: QApplication, isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings_mod, "app_dir", lambda: isolated_env)

    # Seed healthy WAL DBs for library.db, cinema_state.db, music_library.db, comic_state.db, resource_results.sqlite3
    for fname in ("library.db", "cinema_state.db", "music_library.db", "comic_state.db", "resource_results.sqlite3"):
        p = isolated_env / fname
        conn = sqlite3.connect(str(p))
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, val TEXT)")
            conn.execute("INSERT INTO t VALUES (1, ?)", ("x" * 2048,))
            conn.commit()
        finally:
            conn.close()

    # Seed a corrupt bulk_queue.sqlite3 + quarantined files + settings.json.bad + open BT breaker + secret files
    (isolated_env / "bulk_queue.sqlite3").write_bytes(b"NOT_A_VALID_SQLITE_FILE_CORRUPTED" * 10)
    (isolated_env / "cinema_state.db.corrupt.20261211-100000.bak").write_bytes(b"quarantined")
    (isolated_env / "library-damaged-20261211.db").write_bytes(b"damaged")
    (isolated_env / "settings.json.bad").write_text("{broken", encoding="utf-8")
    (isolated_env / "bt_source_health.json").write_text(
        json.dumps(
            {
                "bt_dead_1": {"fails": 3, "cool_until": time.time() + 3600},
                "bt_ok_1": {"fails": 0, "cool_until": 0.0},
            }
        ),
        encoding="utf-8",
    )
    (isolated_env / "javdb_credentials.bin").write_bytes(b"SUPER_SECRET_JAVDB_BYTES_9999")
    (isolated_env / "browser_bridge.json").write_text(
        json.dumps({"token": "SUPER_SECRET_BRIDGE_TOKEN_8888"}),
        encoding="utf-8",
    )

    health = diagnostics.collect_subsystem_health(isolated_env)
    assert set(health["databases"].keys()) == {
        "library.db",
        "cinema_state.db",
        "music_library.db",
        "comic_state.db",
        "resource_results.sqlite3",
        "bulk_queue.sqlite3",
        "ebook_library.db",
    }
    assert health["existing_count"] == 6
    assert health["healthy_count"] == 5
    assert health["unhealthy_count"] == 1
    assert health["databases"]["library.db"]["quick_check"] == "ok"
    assert health["databases"]["bulk_queue.sqlite3"]["ok"] is False
    assert "cinema_state.db.corrupt.20261211-100000.bak" in health["databases"]["cinema_state.db"]["quarantined_files"]
    assert "library-damaged-20261211.db" in health["databases"]["library.db"]["quarantined_files"]
    assert health["settings_recovered"] is True
    assert health["bt_breaker_open_count"] == 1
    assert health["credential_files_status"]["javdb_credentials"] is True
    assert health["credential_files_status"]["browser_bridge"] is True
    assert health["credential_files_status"]["cnhifi_account"] is False
    health_dump = json.dumps(health, ensure_ascii=False)
    assert "SUPER_SECRET_" not in health_dump

    # diagnostics.build_bundle includes subsystem_health.json and leaks ZERO secrets
    bundle_zip = diagnostics.build_bundle(isolated_env / "diag_out", app_dir=isolated_env, settings_dict={})
    with zipfile.ZipFile(bundle_zip, "r") as zf:
        names = set(zf.namelist())
        assert "subsystem_health.json" in names
        assert "browser_bridge.json" not in names
        sub_json = zf.read("subsystem_health.json").decode("utf-8")
        assert "library.db" in sub_json and "SUPER_SECRET_" not in sub_json

    # Remove corrupt bulk_queue.sqlite3 and create a real WAL DB with uncheckpointed frames for WAL checkpoint test
    (isolated_env / "bulk_queue.sqlite3").unlink()
    wal_conn = sqlite3.connect(str(isolated_env / "library.db"))
    try:
        wal_conn.execute("PRAGMA wal_autocheckpoint=0")
        for i in range(2, 60):
            wal_conn.execute("INSERT INTO t VALUES (?, ?)", (i, "payload_" * 200))
        wal_conn.commit()
    finally:
        wal_conn.close()

    host = StudioHost(Settings(out_dir=str(isolated_env / "dl"), auto_update_kernel=False))
    host.set_paused(True)
    toasts: list[str] = []
    host.toast_requested.connect(toasts.append)
    page = ControlCenterPage(host)
    try:
        assert "数据库" in page.subsystem_health_lbl.text()
        assert page.wal_checkpoint_btn.isEnabled() is True
        page.run_wal_checkpoint()
        t0 = time.monotonic()
        while (not page.wal_checkpoint_btn.isEnabled() or page._workers) and time.monotonic() - t0 < 10.0:
            qapp.processEvents()
            time.sleep(0.01)
        qapp.processEvents()
        assert page.wal_checkpoint_btn.isEnabled() is True
        assert any("WAL" in t for t in toasts)
        assert QT.wait_orphans(5000) is True
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        host.shutdown()
        qapp.processEvents()
        qt_helpers.flush_deferred_deletes()
