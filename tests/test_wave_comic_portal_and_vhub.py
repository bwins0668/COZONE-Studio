"""Wave 5 comprehensive offline regression tests: Comic Reader, Bookshelf, Portal & VHub.

100% offline: zero real network requests (socket egress blocked), all env paths isolated under ``tmp_path``.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import struct
import threading
import time
from types import SimpleNamespace
import zipfile
import zlib

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPoint, QPointF, Qt, QUrl
from PySide6.QtGui import QMouseEvent, QWheelEvent
from PySide6.QtNetwork import QNetworkProxyFactory, QNetworkProxyQuery
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from cozone.core import comic_downloads as D
from cozone.core import comic_local as L
from cozone.core import comic_mangadex as M
from cozone.core import comic_models as C
from cozone.core import comic_webtoon as W
from cozone.core.comic_store import ComicStore, Download
from cozone.core.vhub_models import VhubCatalogPage, VhubSiteAdapter, VhubVideoItem
from cozone.core.vhub_resolver import VhubCatalogLoader, VhubStreamResolver
from cozone.gui.studio import comic_section as CS
from cozone.gui.studio import db_portal as DP
from cozone.gui.studio import vhub_browser as VB
from cozone.gui.studio.comic_reader import ComicReader
from cozone.gui.studio.db_detail_page import DbDetailPage
from cozone.gui.studio.db_section import DbSectionProvider, register_db_section, reset_db_sections
from cozone.gui.studio.javdb_workspace import JavdbSectionPage
from cozone.gui.studio.vhub_player_bridge import VhubPlayerBridge
from cozone.gui.studio.vhub_section import VhubSection

GO = lambda: False  # noqa: E731
MD_ID_1 = "11111111-2222-3333-4444-555555555555"
MD_ID_2 = "22222222-3333-4444-5555-666666666666"
MD_CH_1 = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
MD_CH_2 = "bbbbbbbb-cccc-dddd-eeee-ffffffffffff"
MD_CH_3 = "cccccccc-dddd-eeee-ffff-111111111111"
LOLI_TAG = "2d1f5d56-a1e5-4d0d-a961-2193588b08ec"
SHOTA_TAG = "ddefd648-5140-4e5f-ba18-4eca4071d19b"


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def _isolate_env_and_block_network(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from cozone.core import settings

    app_root = tmp_path / "app"
    for name in ("appdata", "localappdata", "home", "temp"):
        d = tmp_path / name
        d.mkdir(parents=True, exist_ok=True)
    app_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TEMP", str(tmp_path / "temp"))
    monkeypatch.setenv("TMP", str(tmp_path / "temp"))
    monkeypatch.setenv("TMPDIR", str(tmp_path / "temp"))
    monkeypatch.setattr(settings, "app_dir", lambda: app_root)

    def _deny_socket(*args, **kwargs):
        raise AssertionError(f"Offline test attempted real socket connection: {args!r}")

    monkeypatch.setattr(socket, "create_connection", _deny_socket)


def _flush_qt(qapp: QApplication) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    qapp.processEvents()


def _wait(fn, timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if fn():
            return True
        time.sleep(0.01)
    QApplication.processEvents()
    return bool(fn())


def _png(w: int = 8, h: int = 12) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    raw = b"".join(b"\0" + b"\x80" * w for _ in range(h))
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def _bmp(w: int, h: int, *, dib_size: int = 40) -> bytes:
    if dib_size == 12:
        dib = struct.pack("<IHHHH", 12, w, h, 1, 24)
    else:
        dib = struct.pack("<IiiHHIIiiII", dib_size, w, h, 1, 24, 0, 0, 0, 0, 0, 0) + b"\x00" * max(0, dib_size - 40)
    hdr = b"BM" + struct.pack("<IHHI", 14 + len(dib), 0, 0, 14 + len(dib))
    return hdr + dib


def _iso_box(btype: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(payload), btype) + payload


def _avif(w: int, h: int, *, major: bytes = b"avif", compat: tuple[bytes, ...] = (b"mif1",), extra_ispe: tuple[int, int] | None = None) -> bytes:
    ftyp = _iso_box(b"ftyp", major + struct.pack(">I", 0) + b"".join(compat))
    ispe_boxes = _iso_box(b"ispe", struct.pack(">III", 0, w, h))
    if extra_ispe is not None:
        ispe_boxes += _iso_box(b"ispe", struct.pack(">III", 0, extra_ispe[0], extra_ispe[1]))
    ipco = _iso_box(b"ipco", ispe_boxes)
    iprp = _iso_box(b"iprp", ipco)
    meta = _iso_box(b"meta", b"\x00\x00\x00\x00" + iprp)
    return ftyp + meta


def _err_kind(fn, *args, **kwargs) -> str:
    with pytest.raises(C.ComicError) as exc:
        fn(*args, **kwargs)
    return exc.value.kind


# =========================================================================== 1. BMP / AVIF image_kind & image_size


def test_bmp_and_avif_image_kind_size_and_pixel_bomb_checks() -> None:
    # BMP BITMAPINFOHEADER bottom-up and top-down (negative height) + BITMAPCOREHEADER
    b_pos = _bmp(320, 240, dib_size=40)
    b_neg = _bmp(640, -480, dib_size=40)
    b_core = _bmp(120, 90, dib_size=12)
    assert C.image_kind(b_pos) == "bmp" and C.image_size(b_pos) == (320, 240)
    assert C.image_kind(b_neg) == "bmp" and C.image_size(b_neg) == (640, 480)
    assert C.image_kind(b_core) == "bmp" and C.image_size(b_core) == (120, 90)
    assert C.check_image(b_neg) == (640, 480)
    assert _err_kind(C.check_image, _bmp(10000, -6001)) == "too_large"
    assert C.image_kind(b"BM plain text not a bitmap header") == ""

    # AVIF major brands avif / avis / mif1 + nested meta/iprp/ipco/ispe + pixel bomb check
    for brand in (b"avif", b"avis", b"mif1"):
        raw = _avif(1080, 1920, major=brand, compat=(b"miaf",))
        assert C.image_kind(raw) == "avif"
        assert C.image_size(raw) == (1080, 1920)
        assert C.check_image(raw) == (1080, 1920)

    # Multiple ispe (thumbnail + primary) chooses largest dimensions; non-AVIF mp4 rejected
    multi = _avif(160, 240, extra_ispe=(1600, 2400))
    assert C.image_size(multi) == (1600, 2400)
    assert _err_kind(C.check_image, _avif(10000, 6001)) == "too_large"
    mp4_box = _iso_box(b"ftyp", b"isom" + struct.pack(">I", 0) + b"mp42")
    assert C.image_kind(mp4_box) == ""


# =========================================================================== 2. Local CBZ/ZIP64, _open close, LRU & cover


def _make_zip64_cbz(path: Path, *, reported_count: int, reported_cd_size: int | None = None) -> Path:
    """Create a real ZIP file and append valid ZIP64 EOCD record + locator + EOCD sentinel values."""
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("001.png", _png(10, 14))
    raw = path.read_bytes()
    eocd_at = raw.rfind(b"PK\x05\x06")
    assert eocd_at >= 0
    prefix = raw[:eocd_at]
    real_cd_size = int.from_bytes(raw[eocd_at + 12:eocd_at + 16], "little")
    cd_offset = int.from_bytes(raw[eocd_at + 16:eocd_at + 20], "little")
    eff_cd_size = real_cd_size if reported_cd_size is None else reported_cd_size

    z64_offset = len(prefix)
    z64_record = struct.pack(
        "<4sQHHIIQQQQ",
        b"PK\x06\x06",
        44,
        45,
        45,
        0,
        0,
        reported_count,
        reported_count,
        eff_cd_size,
        cd_offset,
    )
    z64_locator = struct.pack("<4sIQI", b"PK\x06\x07", 0, z64_offset, 1)
    eocd = struct.pack("<4sHHHHIIH", b"PK\x05\x06", 0, 0, 0xFFFF, 0xFFFF, 0xFFFFFFFF, cd_offset, 0)
    path.write_bytes(prefix + z64_record + z64_locator + eocd)
    return path


def test_local_zip64_preflight_comment_validation_lru_and_cover(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. Standard EOCD comment length verification skips fake PK\x05\x06 bytes inside comment
    fake_sig_cbz = tmp_path / "fake_sig_comment.cbz"
    with zipfile.ZipFile(fake_sig_cbz, "w") as z:
        z.writestr("1.png", _png(6, 8))
        z.comment = b"note PK\x05\x06 trailing"
    L._preflight(fake_sig_cbz)  # must locate real EOCD via comment_len match, not fake signature in comment
    comment_cbz = tmp_path / "comment.cbz"
    with zipfile.ZipFile(comment_cbz, "w") as z:
        z.writestr("1.png", _png(6, 8))
        z.comment = b"regular comic volume comment"
    assert L.page_names(comment_cbz) == ["1.png"]

    # 2. Valid ZIP64 CBZ within MAX_PAGES / MAX_DIRECTORY_BYTES passes _preflight and opens
    ok_z64 = _make_zip64_cbz(tmp_path / "ok64.cbz", reported_count=1)
    L._preflight(ok_z64)
    assert L.page_names(ok_z64) == ["001.png"]

    # 3. ZIP64 CBZ exceeding MAX_PAGES or MAX_DIRECTORY_BYTES is refused BEFORE zipfile.ZipFile
    big_count = _make_zip64_cbz(tmp_path / "big_count.cbz", reported_count=C.MAX_PAGES + 1, reported_cd_size=128)
    big_dir = _make_zip64_cbz(tmp_path / "big_dir.cbz", reported_count=1, reported_cd_size=L.MAX_DIRECTORY_BYTES + 1)
    with monkeypatch.context() as mp:
        mp.setattr(L.zipfile, "ZipFile", lambda *_a: pytest.fail("ZipFile should not be invoked on oversized ZIP64"))
        assert _err_kind(L.page_names, big_count) == "too_large"
        assert _err_kind(L.page_names, big_dir) == "too_large"

    # 4. _open() closes ZipFile on unexpected BaseException during validation
    closed_handles: list[bool] = []
    orig_zf = L.zipfile.ZipFile

    class _SpyZip(orig_zf):
        def infolist(self):
            raise RuntimeError("boom during inspect")

        def close(self) -> None:
            closed_handles.append(True)
            super().close()

    with monkeypatch.context() as mp:
        mp.setattr(L.zipfile, "ZipFile", _SpyZip)
        with pytest.raises(RuntimeError, match="boom"):
            L._open(comment_cbz)
    assert len(closed_handles) >= 1

    # 5. Bounded 16-entry OrderedDict LRU on LocalSource._listed
    src = L.LocalSource()
    for i in range(18):
        ch_dir = tmp_path / f"ch_{i:02d}"
        ch_dir.mkdir()
        (ch_dir / "1.png").write_bytes(_png(4, 4))
        src.pages(str(ch_dir), GO)
    assert len(src._listed) == 16
    assert str(tmp_path / "ch_00") not in src._listed
    assert str(tmp_path / "ch_01") not in src._listed
    assert str(tmp_path / "ch_17") in src._listed

    # 6. cover() skips empty sub-archives and reuses self.read()
    vol_dir = tmp_path / "series"
    vol_dir.mkdir()
    with zipfile.ZipFile(vol_dir / "01_empty.cbz", "w") as z:
        z.writestr("readme.txt", b"no images here")
    with zipfile.ZipFile(vol_dir / "02_valid.cbz", "w") as z:
        z.writestr("p1.bmp", _bmp(16, 12))
    read_calls: list[str] = []
    orig_read = src.read

    def _spy_read(page: C.PageRef, cancel):
        read_calls.append(page.name)
        return orig_read(page, cancel)

    monkeypatch.setattr(src, "read", _spy_read)
    cov = src.cover(str(vol_dir), GO)
    assert C.image_kind(cov) == "bmp" and C.image_size(cov) == (16, 12)
    assert read_calls == ["p1.bmp"]


# =========================================================================== 3. ComicStore concurrency, rollback & downloads


def test_comic_store_lock_rollback_version_guard_and_download_state_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. RLock concurrency across threads
    store = ComicStore(tmp_path / "db1")
    assert isinstance(store._lock, type(threading.RLock()))
    errors: list[Exception] = []

    def _worker(idx: int) -> None:
        try:
            for j in range(10):
                store.set_pref(f"k:{idx}:{j}", str(j))
                assert store.pref(f"k:{idx}:{j}") == str(j)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert errors == []

    # 2. _set_aside handles -journal and rolls back all renames on sidecar OSError
    from cozone.core import comic_store as store_mod

    db_file = tmp_path / "rb" / "comic_state.db"
    db_file.parent.mkdir(parents=True)
    for suffix, payload in (("", b"main"), ("-wal", b"wal"), ("-shm", b"shm"), ("-journal", b"jnl")):
        Path(f"{db_file}{suffix}").write_bytes(payload)

    orig_rename = os.rename

    def _fail_on_journal(src, dst):
        if str(src).endswith("-journal"):
            raise OSError("locked journal")
        return orig_rename(src, dst)

    with monkeypatch.context() as mp:
        mp.setattr(store_mod.os, "rename", _fail_on_journal)
        with pytest.raises(OSError, match="locked journal"):
            store_mod._set_aside(db_file)

    # Every sidecar rolled back to its original path with intact contents
    assert db_file.read_bytes() == b"main"
    assert Path(f"{db_file}-wal").read_bytes() == b"wal"
    assert Path(f"{db_file}-shm").read_bytes() == b"shm"
    assert Path(f"{db_file}-journal").read_bytes() == b"jnl"
    assert list(db_file.parent.glob("comic-damaged-*")) == []

    # Succeeding _set_aside moves -journal too
    store_mod._set_aside(db_file)
    damaged = list(db_file.parent.glob("comic-damaged-*.db"))
    assert len(damaged) == 1
    assert Path(f"{damaged[0]}-journal").read_bytes() == b"jnl"

    # 3. PRAGMA user_version is skipped when DB is already at VERSION
    exec_sql: list[str] = []
    orig_connect = store_mod.sqlite3.connect

    class _ConnProxy:
        def __init__(self, inner):
            self._inner = inner

        def execute(self, sql, *args):
            exec_sql.append(str(sql))
            return self._inner.execute(sql, *args)

        def __enter__(self):
            self._inner.__enter__()
            return self

        def __exit__(self, *a):
            return self._inner.__exit__(*a)

        def close(self):
            return self._inner.close()

    with monkeypatch.context() as mp:
        mp.setattr(store_mod.sqlite3, "connect", lambda *a, **kw: _ConnProxy(orig_connect(*a, **kw)))
        ComicStore(tmp_path / "db1")
    assert not any("user_version=" in s for s in exec_sql), exec_sql

    # 4. comic_downloads.state() guards against ValueError on malformed chapter IDs
    store.add_download(Download("webtoon/a/1#1", "comic-1", "第 1 话", 5, str(tmp_path / "out")))
    assert D.state(store, "webtoon/a/1#1") == D.State("none")


# =========================================================================== 4. MangaDex fixes


class _Clock:
    def __init__(self, t: float = 5000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def sleep(self, sec: float) -> None:
        self.t += max(0.0, float(sec))


class _MdNet:
    def __init__(self, *answers) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[str, str, bytes | None]] = []

    def __call__(self, method: str, url: str, *, max_bytes: int, cancel=None, body=None, timeout: float = 30.0):
        _ = (max_bytes, cancel, timeout)
        self.calls.append((method, url, body))
        ans = self.answers.pop(0)
        if isinstance(ans, Exception):
            raise ans
        status, headers, payload = ans
        return status, headers, json.dumps(payload).encode() if isinstance(payload, dict) else payload


def _md_src(*answers):
    clk = _Clock()
    net = _MdNet(*answers)
    src = M.MangaDexSource(http=net, clock=clk, wall=clk, sleep=clk.sleep, max_retries=0)
    src.reports = []
    src._report.put = src.reports.append
    return src, net, clk


def _md_home(base="https://node.mangadex.network"):
    return 200, {}, {"result": "ok", "baseUrl": base, "chapter": {"hash": "ab" * 16, "data": ["1.png"]}}


def test_mangadex_no_false_reports_retry_after_and_bilingual_merge() -> None:
    # 1. too_large (pixel bomb): no @Home report, no fresh=True retry
    bomb = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8 + struct.pack(">II", 10000, 6001)
    src, net, _ = _md_src(_md_home(), (200, {}, bomb))
    refs = src.pages(MD_CH_1, GO)
    assert _err_kind(src.read, refs[0], GO) == "too_large"
    assert len(net.calls) == 2 and src.reports == []

    # 2. Non-HTML unsupported bytes: no @Home report, no fresh=True retry
    src2, net2, _ = _md_src(_md_home(), (200, {}, b"\x00\x01binary-garbage"))
    refs2 = src2.pages(MD_CH_1, GO)
    assert _err_kind(src2.read, refs2[0], GO) == "unsupported"
    assert len(net2.calls) == 2 and src2.reports == []

    # 3. Pre-HTTP local network connection error: no @Home report, no fresh=True retry
    src3, net3, _ = _md_src(_md_home(), C.ComicError("网络连接失败，可检查网络或代理后重试", "network"))
    refs3 = src3.pages(MD_CH_1, GO)
    assert _err_kind(src3.read, refs3[0], GO) == "network"
    assert len(net3.calls) == 2 and src3.reports == []

    # 4. 429 and 403 with Retry-After in _picture() block the source without retry or report
    src4, net4, clk4 = _md_src(_md_home(), (429, {"retry-after": "120"}, b""))
    refs4 = src4.pages(MD_CH_1, GO)
    assert _err_kind(src4.read, refs4[0], GO) == "limited"
    assert len(net4.calls) == 2 and src4.reports == []
    assert _err_kind(src4.read, refs4[0], GO) == "limited" and len(net4.calls) == 2
    clk4.t += 121

    src5, net5, _ = _md_src(_md_home(), (403, {"retry-after": "90"}, b""))
    refs5 = src5.pages(MD_CH_1, GO)
    assert _err_kind(src5.read, refs5[0], GO) == "limited"
    assert len(net5.calls) == 2 and src5.reports == []

    # 5. Bilingual merge mode merges zh + en, preferring Chinese on duplicate chapter numbers & keeping missing English
    def _ch_row(cid: str, num: str, lang: str) -> dict:
        return {
            "id": cid,
            "attributes": {"chapter": num, "title": f"t-{num}-{lang}", "translatedLanguage": lang, "pages": 5, "externalUrl": None},
            "relationships": [],
        }

    feed = {
        "result": "ok",
        "total": 4,
        "data": [
            _ch_row(MD_CH_1, "1", "zh"),
            _ch_row(MD_CH_2, "1", "en"),
            _ch_row(MD_CH_3, "2", "en"),
            _ch_row(MD_ID_2, "3", "zh-hk"),
        ],
    }
    src6, net6, _ = _md_src((200, {}, feed))
    src6.languages = ("zh", "zh-hk", "en")
    src6.merge_languages = True
    ch_page = src6.chapters(MD_ID_1, 1, GO)
    assert [(c.number, c.language) for c in ch_page.chapters] == [("1", "zh"), ("2", "en"), ("3", "zh-hk")]
    assert "translatedLanguage%5B%5D=en" in net6.calls[0][1]

    # 6. BLOCKED_TAGS unconditionally excluded in every category browse query & response
    blocked_manga = {
        "id": MD_ID_1,
        "type": "manga",
        "attributes": {
            "title": {"en": "Blocked"},
            "altTitles": [],
            "contentRating": "safe",
            "tags": [{"id": SHOTA_TAG, "attributes": {"name": {"en": "S"}}}],
        },
        "relationships": [],
    }
    safe_manga = {
        "id": MD_ID_2,
        "type": "manga",
        "attributes": {"title": {"zh": "合规漫画"}, "altTitles": [], "contentRating": "safe", "tags": []},
        "relationships": [],
    }
    src7, net7, _ = _md_src((200, {}, {"result": "ok", "total": 2, "data": [blocked_manga, safe_manga]}))
    res = src7.browse("fantasy", 1, GO)
    assert [i.id for i in res.items] == [MD_ID_2]
    assert LOLI_TAG in net7.calls[0][1] and SHOTA_TAG in net7.calls[0][1]


# =========================================================================== 5. WEBTOON fixes & gap skip


def test_webtoon_403_fetch_and_nested_div_extraction() -> None:
    clk = _Clock()
    calls: list[tuple[str, str]] = []
    answers: list = [
        (
            200,
            {},
            """
            <div id="_imageList">
              <div class="wrap"><img src="https://webtoon-phinf.pstatic.net/p1.jpg"></div>
              <div class="wrap"><div><img data-url="https://swebtoon-phinf.pstatic.net/p2.jpg"></div></div>
              <img data-src="https://mwebtoon-phinf.pstatic.net/p3.jpg">
            </div>
            <div id="footer"><img src="https://webtoon-phinf.pstatic.net/outside.jpg"></div>
            """.encode(),
        ),
        (403, {}, b""),
        (403, {"retry-after": "120"}, b""),
    ]

    def _http(method, url, *, max_bytes, cancel=None, body=None, timeout=30.0, referer=""):
        calls.append((url, referer))
        return answers.pop(0)

    src = W.WebtoonSource(http=_http, clock=clk, wall=clk, sleep=clk.sleep, retries=0)
    refs = src.pages("fantasy/demo/100#1", GO)
    assert len(refs) == 3  # nested divs NOT truncated, footer image NOT included!
    assert _err_kind(src.read, refs[0], GO) == "network"  # bare single-image 403 does not lock whole site
    assert _err_kind(src.read, refs[1], GO) == "limited"  # 403 with Retry-After locks source
    assert _err_kind(src.read, refs[2], GO) == "limited"  # subsequent request blocked without hitting network
    assert len(calls) == 3


# =========================================================================== 6. Reader fixes & Feature B.1


def test_reader_overlay_fullscreen_no_redecode_anchor_zoom_scrubber_jump_and_spread_offset(qapp: QApplication) -> None:
    reader = ComicReader()
    reader.resize(900, 680)
    reader.show()
    qapp.processEvents()
    try:
        refs = [C.PageRef("c1", i, f"{i}.png") for i in range(20)]
        reader.open("测试章节", refs, lambda _p, _s: _png(200, 300), mode="double", rtl=True, spread_offset=False)
        qapp.processEvents()

        # 1. Double mode spread counter & final even-page spread progress
        assert reader.counter.text() == "1 / 20"
        reader.canvas.goto(1)
        assert reader.counter.text() == "2-3 / 20"

        # Toggle spread_offset via O key: [0,1], [2,3], ..., [18,19]
        offsets: list[bool] = []
        reader.spread_offset_changed.connect(offsets.append)
        QTest.keyClick(reader.canvas, Qt.Key_O)
        assert offsets == [True] and reader.canvas.spread_offset is True
        assert reader.spread_offset_btn.text() == "双页偏移"
        assert reader.canvas._spread(0) == [0, 1]
        assert [i for i, _r in reader.canvas._rects] == [1, 0]  # RTL order: page 1 left, page 0 right
        assert reader.counter.text() == "1-2 / 20"

        # Final even-page spread [18, 19] -> displays "19-20 / 20" and saves final page index 19
        saved: list[tuple] = []
        reader.progress.connect(lambda *a: saved.append(a))
        reader.canvas.goto(18)
        assert reader.counter.text() == "19-20 / 20"
        reader.flush()
        assert saved[-1][:2] == (19, 20)

        # 2. Scrubber bar is RTL-aware in RTL double mode and jumps pages
        assert reader.scrubber.invertedAppearance() is True
        reader.scrubber.setValue(4)
        assert reader.canvas.current == 4 and reader.counter.text() == "5-6 / 20"

        # 3. G key / clickable counter opens inline page-jump spinbox popup and jumps cleanly
        QTest.keyClick(reader.canvas, Qt.Key_G)
        qapp.processEvents()
        assert reader._jump_popup is not None and reader._jump_popup.isVisible()
        reader._jump_spin.setValue(11)
        reader._jump_go.click()
        qapp.processEvents()
        assert not reader._jump_popup.isVisible()
        assert reader.canvas.current in (10, 11)

        # Esc closes open jump popup without exiting fullscreen
        reader.set_fullscreen(True)
        qapp.processEvents()
        canvas_size_full = reader.canvas.size()
        reader.open_page_jump()
        qapp.processEvents()
        assert reader._jump_popup.isVisible()
        assert reader.handle_escape() is True
        assert not reader._jump_popup.isVisible() and reader._full is True

        # 4. Fullscreen floating overlay hover NEVER resizes ComicCanvas or triggers _redecode()
        redecodes: list[bool] = []
        orig_redecode = reader.canvas._redecode
        reader.canvas._redecode = lambda: (redecodes.append(True), orig_redecode())[1]
        reader.canvas._resized.stop()

        ev_top = QMouseEvent(QEvent.MouseMove, QPointF(100, 10), QPointF(100, 10), Qt.NoButton, Qt.NoButton, Qt.NoModifier)
        QApplication.sendEvent(reader.canvas.viewport(), ev_top)
        qapp.processEvents()
        assert reader.bar.isVisible() and not reader.scrubber_bar.isVisible()
        assert reader.canvas.size() == canvas_size_full

        ev_bot = QMouseEvent(
            QEvent.MouseMove,
            QPointF(100, reader.height() - 8),
            QPointF(100, reader.height() - 8),
            Qt.NoButton,
            Qt.NoButton,
            Qt.NoModifier,
        )
        QApplication.sendEvent(reader.canvas.viewport(), ev_bot)
        qapp.processEvents()
        assert reader.scrubber_bar.isVisible() and not reader.bar.isVisible()
        assert reader.canvas.size() == canvas_size_full
        assert not reader.canvas._resized.isActive() and redecodes == []

        reader.set_fullscreen(False)
        qapp.processEvents()

        # 5. Ctrl+Wheel zoom in strip mode preserves _anchor()
        reader.open("长条测试", refs, lambda _p, _s: _png(400, 800), start=10, mode="strip")
        qapp.processEvents()
        assert reader.scrubber.invertedAppearance() is False
        before_anchor = reader.canvas._anchor()
        wheel = QWheelEvent(
            QPointF(200, 200),
            QPointF(200, 200),
            QPoint(0, 0),
            QPoint(0, 120),
            Qt.NoButton,
            Qt.ControlModifier,
            Qt.NoScrollPhase,
            False,
        )
        reader.canvas.wheelEvent(wheel)
        after_anchor = reader.canvas._anchor()
        assert reader.canvas.zoom > 1.0
        assert after_anchor[0] == before_anchor[0]
        assert abs(after_anchor[1] - before_anchor[1]) < 0.05

        # 6. hideEvent flushes pending progress BEFORE stopping _save
        saved.clear()
        reader.canvas.goto(12)
        assert reader._save.isActive()
        reader.hide()
        qapp.processEvents()
        assert len(saved) == 1 and saved[0][0] == 12
    finally:
        reader.shut()
        reader.close()
        reader.deleteLater()
        _flush_qt(qapp)


# =========================================================================== 7. ComicSection: single-query states,
#                WEBTOON gap skip, cross-page stepping, retry page=1, Feature B.2 (shelf search/filter/sort + MD 21 cats + updates)


class _StubOnline:
    key = "mangadex"
    title = "MangaDex"
    online = True
    reading = "single"
    right_to_left = True

    def __init__(self) -> None:
        self.languages = M.LANGUAGES
        self.merge_languages = False
        self.ratings = M.RATINGS
        self.category = "latest"
        self.calls: list[tuple] = []
        self.pages_by_ch_page: dict[int, list[C.Chapter]] = {
            1: [C.Chapter(MD_CH_1, "第 1 话", "1", "zh", "组A", 4), C.Chapter(MD_CH_2, "第 2 话", "2", "zh", "组A", 4)],
            2: [C.Chapter(MD_CH_3, "第 3 话", "3", "zh", "组A", 4)],
        }
        self.latest_total = 2

    def search(self, query: str, page: int, cancel) -> C.ComicPage:
        self.calls.append(("search", query, page, self.category, self.merge_languages))
        return C.ComicPage([C.ComicItem("mangadex", MD_ID_1, f"MD-{self.category}")], page, False, 1)

    def detail(self, comic_id: str, cancel) -> C.ComicDetail:
        return C.ComicDetail(C.ComicItem("mangadex", comic_id, "MD作品"))

    def chapters(self, comic_id: str, page: int, cancel) -> C.ChapterPage:
        self.calls.append(("chapters", comic_id, page))
        rows = list(self.pages_by_ch_page.get(page, []))
        has_next = (page + 1) in self.pages_by_ch_page and bool(self.pages_by_ch_page[page + 1])
        return C.ChapterPage(rows, page, has_next, self.latest_total)

    def pages(self, ch_id: str, cancel) -> list[C.PageRef]:
        return [C.PageRef(ch_id, i, f"{i}.png") for i in range(4)]

    def read(self, page: C.PageRef, cancel) -> bytes:
        return _png(120, 180)

    def cover(self, url: str, cancel) -> bytes:
        return _png(60, 90)

    def close(self) -> None:
        pass


class _StubWebtoon(_StubOnline):
    key = "webtoon"
    title = "WEBTOON"
    reading = "strip"
    right_to_left = False

    def __init__(self) -> None:
        super().__init__()
        self.category = "today"
        self.missing_eps: set[str] = set()
        self.ep_total = 5

    def search(self, query: str, page: int, cancel) -> C.ComicPage:
        self.calls.append(("search", query, page, self.category))
        return C.ComicPage([C.ComicItem("webtoon", "fantasy/demo/10", "全知讀者視角")], page, False, 1)

    def detail(self, comic_id: str, cancel) -> C.ComicDetail:
        return C.ComicDetail(C.ComicItem("webtoon", comic_id, "全知讀者視角"))

    def chapters(self, comic_id: str, page: int, cancel) -> C.ChapterPage:
        self.calls.append(("chapters", comic_id, page))
        rows = [C.Chapter(f"{comic_id}#{n}", f"第 {n} 话", str(n), "zh-hk", "", 0) for n in range(1, self.ep_total + 1)]
        return C.ChapterPage(rows, page, False, self.ep_total)

    def pages(self, ch_id: str, cancel) -> list[C.PageRef]:
        self.calls.append(("pages", ch_id))
        if ch_id in self.missing_eps:
            raise C.ComicError("这一话不能在这里看，可到原站看", "external")
        return [C.PageRef(ch_id, i, "") for i in range(3)]


def test_comic_section_single_query_refresh_gap_skip_cross_page_and_retry_page1(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = ComicStore(tmp_path / "sec_db")
    md = _StubOnline()
    wt = _StubWebtoon()
    sec = CS.ComicSection(store=store, online=md, webtoon=wt)
    sec.resize(1000, 700)
    sec.show()
    monkeypatch.setattr(sec.covers, "want", lambda *_a, **_kw: None)
    try:
        # 1. Single-query _refresh_states (100 chapters -> 1 store.downloads() call, 0 store.download() calls)
        sec._item = C.ComicItem("mangadex", MD_ID_1, "百话测试")
        many = [C.Chapter(f"{i:08d}" + MD_CH_1[8:], f"第 {i} 话", str(i), "zh", "", 2) for i in range(100)]
        single_calls: list[str] = []
        batch_calls: list[str] = []
        orig_downloads = store.downloads
        monkeypatch.setattr(store, "download", lambda ch: (single_calls.append(ch), None)[1])
        monkeypatch.setattr(store, "downloads", lambda cid: (batch_calls.append(cid), orig_downloads(cid))[1])
        sec._set_chapters(many)
        assert len(batch_calls) == 1 and single_calls == []

        # 2. _load retries page=1 when saved chapter_page > 1 yields empty chapters after language change
        md.pages_by_ch_page[3] = []
        store.set_pref(f"chapter_page:mangadex:{MD_ID_1}", "3")
        sec._open_item(C.ComicItem("mangadex", MD_ID_1, "MD作品"))
        assert _wait(lambda: sec._worker is None and sec.list.count() == 2)
        assert ("chapters", MD_ID_1, 3) in md.calls and ("chapters", MD_ID_1, 1) in md.calls
        assert store.pref(f"chapter_page:mangadex:{MD_ID_1}") == "1"

        # 3. Cross-page chapter stepping (page 1 -> page 2 -> page 1) + spread_offset persistence
        sec._open_chapter(sec._chapters[1], start=0)  # last chapter of page 1 (MD_CH_2)
        assert _wait(lambda: sec.stack.currentWidget() is sec.reader and sec._chapter.id == MD_CH_2)
        assert sec.reader.next_chapter.isEnabled()  # page 2 exists!
        sec.reader.toggle_spread_offset()
        assert store.spread_offset("mangadex", MD_ID_1) is True

        sec.reader.chapter_requested.emit(1)
        assert _wait(lambda: sec._chapter is not None and sec._chapter.id == MD_CH_3)
        assert sec._chapter_page == 2 and sec.reader.prev_chapter.isEnabled()
        assert sec.reader.canvas.spread_offset is True  # persisted per comic

        sec.reader.chapter_requested.emit(-1)
        assert _wait(lambda: sec._chapter is not None and sec._chapter.id == MD_CH_2)
        assert sec._chapter_page == 1

        # 4. WEBTOON gap auto-skip: ep 2 & ep 3 deleted -> stepping next from ep 1 skips 2 gaps to ep 4
        wt.missing_eps = {"fantasy/demo/10#2", "fantasy/demo/10#3"}
        sec._open_item(C.ComicItem("webtoon", "fantasy/demo/10", "全知讀者視角"), read=True)
        assert _wait(lambda: sec.stack.currentWidget() is sec.reader and sec._chapter.id == "fantasy/demo/10#1")
        sec.reader.chapter_requested.emit(1)
        assert _wait(lambda: sec._chapter is not None and sec._chapter.id == "fantasy/demo/10#4")
        assert "跳过 2 个" in sec.reader.notice.text()

        # 5. ComicSection.hideEvent flushes reader progress before stopping _save
        sec.reader.canvas.goto(2)
        assert sec.reader._save.isActive()
        sec.hide()
        qapp.processEvents()
        assert store.progress("webtoon", "fantasy/demo/10").page == 2
    finally:
        sec.shutdown()
        sec.close()
        sec.deleteLater()
        _flush_qt(qapp)


def test_comic_section_feature_b2_shelf_search_filter_sort_md_21_categories_and_update_check(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = ComicStore(tmp_path / "b2_db")
    md = _StubOnline()
    wt = _StubWebtoon()
    sec = CS.ComicSection(store=store, online=md, webtoon=wt)
    sec.resize(1000, 700)
    sec.show()
    monkeypatch.setattr(sec.covers, "want", lambda *_a, **_kw: None)
    try:
        # 1. MangaDex 21-category discovery & bilingual merge language choice
        sec.where._buttons["online"].click()
        assert _wait(lambda: sec._worker is None)
        assert sec.category.isVisible()
        assert sec.category.count() == len(M.CATEGORIES) == 21
        assert sec.category.findData("fantasy") >= 0
        sec.category.setCurrentIndex(sec.category.findData("fantasy"))
        sec.category.activated.emit(sec.category.currentIndex())
        assert _wait(lambda: sec._worker is None)
        assert md.category == "fantasy" and md.calls[-1][:4] == ("search", "", 1, "fantasy")

        # Bilingual merge option in language combo
        merge_idx = sec.language.findData("zh,zh-hk,en:merge")
        assert merge_idx >= 0
        sec.language.setCurrentIndex(merge_idx)
        sec.language.activated.emit(merge_idx)
        assert _wait(lambda: sec._worker is None)
        assert md.merge_languages is True and md.languages == ("zh", "zh-hk", "en")

        # Switching back to WEBTOON restores WEBTOON categories
        sec.where._buttons["webtoon"].click()
        assert _wait(lambda: sec._worker is None)
        assert sec.category.count() == len(W.CATEGORIES)

        # 2. Seed shelf items across sources + timestamps for instant filter/sort
        store.add(C.ComicItem("webtoon", "fantasy/demo/10", "全知讀者視角"))
        time.sleep(0.01)
        store.add(C.ComicItem("mangadex", MD_ID_1, "葬送的芙莉莲"))
        time.sleep(0.01)
        store.add(C.ComicItem("local", str(tmp_path / "book"), "本机漫画"))
        store.save_progress("webtoon", "fantasy/demo/10", "fantasy/demo/10#1", "第 1 话", 0, 3, "strip", False)
        store.set_latest_marker("webtoon", "fantasy/demo/10", "5|fantasy/demo/10#5")
        store.set_latest_marker("mangadex", MD_ID_1, f"2|{MD_CH_2}")

        md.calls.clear()
        wt.calls.clear()
        sec.where._buttons["shelf"].click()
        qapp.processEvents()

        # Entering shelf does NOT automatically check updates!
        assert md.calls == [] and wt.calls == []
        assert sec.search.isVisible() and sec.shelf_source.isVisible() and sec.shelf_sort.isVisible()
        assert sec.check_updates_button.isVisible()
        assert sec.grid.count() == 3

        # 0ms Simplified-Chinese filter finds Traditional-Chinese title via comic_webtoon.fold
        sec.search.setText("全知读者")
        qapp.processEvents()
        assert sec.grid.count() == 1 and sec.grid.item(0).data(CS._DATA).id == "fantasy/demo/10"
        assert md.calls == [] and wt.calls == []

        # Source filter
        sec.search.clear()
        sec.shelf_source.setCurrentIndex(sec.shelf_source.findData("local"))
        sec.shelf_source.activated.emit(sec.shelf_source.currentIndex())
        assert sec.grid.count() == 1 and sec.grid.item(0).data(CS._DATA).source == "local"

        # Sort by title vs added vs recent
        sec.shelf_source.setCurrentIndex(sec.shelf_source.findData("all"))
        sec.shelf_source.activated.emit(sec.shelf_source.currentIndex())
        sec.shelf_sort.setCurrentIndex(sec.shelf_sort.findData("added"))
        sec.shelf_sort.activated.emit(sec.shelf_sort.currentIndex())
        assert sec.grid.item(0).data(CS._DATA).source == "local"  # added last

        sec.shelf_sort.setCurrentIndex(sec.shelf_sort.findData("recent"))
        sec.shelf_sort.activated.emit(sec.shelf_sort.currentIndex())
        assert sec.grid.item(0).data(CS._DATA).id == "fantasy/demo/10"  # read most recently

        # 3. Explicit user-triggered 「检查更新」 badges updated series with 「有更新」
        wt.ep_total = 6  # new episode published on WEBTOON!
        sec.check_updates_button.click()
        assert _wait(lambda: sec._update_worker is None and "发现 1 部有更新" in sec.state.label.text())
        assert store.has_update("webtoon", "fantasy/demo/10") is True
        assert store.has_update("mangadex", MD_ID_1) is False
        assert any("有更新" in sec.grid.item(i).text() for i in range(sec.grid.count()))
        # Verified: WEBTOON checked via chapters(id, 1) -> never search, never page=1
        assert all(c[0] == "chapters" for c in wt.calls)
    finally:
        sec.shutdown()
        sec.close()
        sec.deleteLater()
        _flush_qt(qapp)


# =========================================================================== 8. Portal, Detail Page & JavdbSectionPage


def test_portal_active_reenter_with_params_and_javdb_escape_and_gallery_on_leave(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. DbPortalOverlay.switch_section(active_key, params) re-calls on_enter when params is non-empty
    enters: list[dict] = []

    class _SpySection(QWidget):
        def __init__(self) -> None:
            super().__init__()
            self.section_key = "spy"

        def on_enter(self, params=None) -> None:
            enters.append(dict(params or {}))

    reset_db_sections()
    host = QWidget()
    host.resize(800, 600)
    host.show()
    try:
        register_db_section(DbSectionProvider(key="spy", title="SPY", order=1, factory=lambda _p: _SpySection()))
        portal = DP.open_portal(host)
        assert enters == [{}]
        assert portal.switch_section("spy", {}) is True
        assert enters == [{}]  # empty params remains no-op
        assert portal.switch_section("spy", {"source": "jable"}) is True
        assert enters == [{}, {"source": "jable"}]  # non-empty params delivered!
    finally:
        DP.close_portal(host)
        host.close()
        host.deleteLater()
        reset_db_sections()
        DP.register_default_db_sections()
        _flush_qt(qapp)

    # 2. DbDetailPage.on_leave() closes open gallery; JavdbSectionPage.handle_escape() walks gallery -> full -> side -> close -> False
    closed_gallery: list[bool] = []

    class _FakeGallery:
        is_open = True

        def close_gallery(self) -> None:
            self.is_open = False
            closed_gallery.append(True)

        def shutdown(self) -> None:
            self.is_open = False

        def deleteLater(self) -> None:  # noqa: N802
            pass

    class _StubDetailClient:
        def movie_detail(self, mid):
            return {"id": mid, "number": "TEST-1", "title": "Title"}

        def movie_magnets(self, mid):
            return []

        def movie_reviews(self, mid, page=1, limit=20):
            return []

        def related_lists(self, mid):
            return []

    detail = DbDetailPage(_StubDetailClient(), "m1")
    try:
        assert _wait(lambda: detail.state == "content")
        detail._gallery = _FakeGallery()
        detail.on_leave()
        assert closed_gallery == [True] and detail._gallery.is_open is False
    finally:
        detail.shutdown()
        detail.deleteLater()
        _flush_qt(qapp)

    # JavdbSectionPage.handle_escape() without constructing real network clients
    from cozone.gui.studio import javdb_workspace as JW

    class _NoNetClient:
        def is_closed(self):
            return False

        def set_token(self, _t):
            pass

        def clear_token(self):
            pass

        def close(self):
            pass

        def latest_movies(self, **_kw):
            return {"movies": []}

        def movie_detail(self, mid, **_kw):
            return {"id": mid, "number": "N-1", "title": "T"}

        def movie_magnets(self, mid):
            return []

    monkeypatch.setattr(JW, "JavdbApiClient", lambda proxy_getter=None: _NoNetClient())
    monkeypatch.setattr(JW, "JavdbCredentialStore", lambda: SimpleNamespace(load_credentials=lambda: None))
    monkeypatch.setattr(JW._JavdbWorkspaceController, "_fetch_poster_bytes", lambda self, url: b"")

    page = JavdbSectionPage()
    page.resize(1200, 800)
    page.show()
    qapp.processEvents()
    try:
        assert page.handle_escape() is False  # no detail open -> lets portal exit
        page._open_detail_view("m1")
        qapp.processEvents()
        assert page._detail_page is not None and page.panel_state == "side"
        fake_g = _FakeGallery()
        page._detail_page._gallery = fake_g
        page._set_panel_full(True)
        assert page.panel_state == "full"

        # 1st Esc closes gallery
        assert page.handle_escape() is True and fake_g.is_open is False and page.panel_state == "full"
        # 2nd Esc restores full -> side
        assert page.handle_escape() is True and page.panel_state == "side"
        # 3rd Esc closes detail panel
        assert page.handle_escape() is True and page._detail_page is None and page.panel_state == "closed"
        # 4th Esc returns False (portal may exit)
        assert page.handle_escape() is False

        # Reopen with gallery -> on_leave() closes gallery cleanly
        page._open_detail_view("m1")
        fake_g2 = _FakeGallery()
        page._detail_page._gallery = fake_g2
        page.on_leave()
        assert fake_g2.is_open is False
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush_qt(qapp)


# =========================================================================== 9. VHub QueuedConnection, worker release,
#                proxy reset & VhubSection.shutdown() teardown order


def test_vhub_queued_connections_subtitle_worker_release_proxy_reset_and_shutdown_order(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. VhubStreamResolver & VhubCatalogLoader deliver Tier-1 done on GUI main thread
    resolver = VhubStreamResolver()
    loader = VhubCatalogLoader()
    resolved_threads: list[bool] = []
    loaded_threads: list[bool] = []
    resolver.resolved.connect(lambda _rid, _res: resolved_threads.append(threading.current_thread() is threading.main_thread()))
    loader.loaded.connect(lambda _rid, _cat: loaded_threads.append(threading.current_thread() is threading.main_thread()))
    try:
        item = VhubVideoItem(
            site_key="stub",
            video_id="v1",
            title="Test",
            url="https://example.org/v1",
            cover_url="https://cdn.example.org/v1/cover.jpg",
            direct_play_url="https://cdn.example.org/v1/master.m3u8",
        )
        resolver.resolve_async(item, adapter=None)
        assert _wait(lambda: len(resolved_threads) == 1)
        assert resolved_threads == [True]

        class _StubAdapter(VhubSiteAdapter):
            key = "stub"
            title = "Stub"
            mirrors = ("https://example.org",)
            requires_webengine_catalog = False
            requires_webengine_stream = False

            def fetch_catalog(self, **_kw):
                return VhubCatalogPage(site_key="stub", items=(item,), page=1, has_next=False)

        loader.load_async(_StubAdapter(), category="all", page=1)
        assert _wait(lambda: len(loaded_threads) == 1)
        assert loaded_threads == [True]
    finally:
        resolver.shutdown()
        loader.shutdown()

    # 2. VhubPlayerBridge._on_subtitle_loaded releases self._sub_worker even while isRunning() is True
    bridge = VhubPlayerBridge()
    set_track_threads: list[tuple[bool, str]] = []
    fake_track = SimpleNamespace(source_name="中文字幕")

    class _FakePlayer:
        def set_subtitle_track(self, track, label=""):
            set_track_threads.append((threading.current_thread() is threading.main_thread(), label))

    fake_win = SimpleNamespace(player=_FakePlayer())
    bridge._window = fake_win
    bridge._play_gen = 7
    bridge._subtitle_fetcher = lambda url, source_name="", proxy=None: fake_track
    try:
        bridge._start_subtitle_download(fake_win, "https://cdn.example.org/sub.vtt", "中文", 7)
        assert _wait(lambda: len(set_track_threads) == 1 and bridge._sub_worker is None)
        assert set_track_threads == [(True, "中文")]

        # Explicitly simulate done callback arriving while worker.isRunning() still reports True
        released: list[object] = []

        class _RunningWorker:
            done = SimpleNamespace(disconnect=lambda: None)

            def isRunning(self):  # noqa: N802
                return True

            def cancel(self):
                pass

        wk = _RunningWorker()
        bridge._sub_worker = wk
        from cozone.gui.studio import vhub_player_bridge as vpb_mod

        with monkeypatch.context() as mp:
            mp.setattr(vpb_mod, "release", lambda w: released.append(w) or True)
            bridge._on_subtitle_loaded(fake_win, fake_track, None, "中文", 7, worker=wk)
        assert bridge._sub_worker is None and released == [wk]
    finally:
        bridge.shutdown()

    # 3. vhub_browser._apply_vhub_network_proxy("") clears application proxy factory
    try:
        assert VB._apply_vhub_network_proxy("http://127.0.0.1:7890") is True
        assert VB._APP_PROXY_FACTORY is not None
        assert VB._apply_vhub_network_proxy("") is False
        assert VB._APP_PROXY_FACTORY is None
        res = QNetworkProxyFactory.proxyForQuery(QNetworkProxyQuery(QUrl("https://example.org/")))
        assert all(p.port() != 7890 for p in res)
    finally:
        VB._reset_vhub_network_proxy()

    # 4. VhubSection.shutdown() tears down child QWebEnginePage and deactivates _vhub_request_guard BEFORE releasing _profile
    events: list[str] = []

    class _FakeGuard(QObject):
        def deactivate(self) -> None:
            events.append("guard_deactivate")

    class _FakeWebEnginePage(QObject):
        def setUrlRequestInterceptor(self, ic) -> None:  # noqa: N802
            events.append(f"page_clear_ic:{ic}")

        def setUrl(self, url) -> None:  # noqa: N802
            events.append(f"page_set_url:{url.toString()}")

    class _FakeProfile(QObject):
        def __init__(self) -> None:
            super().__init__()
            self._vhub_request_guard = _FakeGuard(self)

        def setUrlRequestInterceptor(self, ic) -> None:  # noqa: N802
            events.append(f"profile_clear_ic:{ic}")

    sec = VhubSection()
    try:
        prof = _FakeProfile()
        _FakeWebEnginePage(prof)
        sec._profile = prof
        sec.shutdown()
        assert sec._profile is None
        assert "page_clear_ic:None" in events
        assert "guard_deactivate" in events
        assert "profile_clear_ic:None" in events
        assert events.index("page_clear_ic:None") < events.index("guard_deactivate") < events.index("profile_clear_ic:None")
    finally:
        sec.close()
        sec.deleteLater()
        _flush_qt(qapp)
