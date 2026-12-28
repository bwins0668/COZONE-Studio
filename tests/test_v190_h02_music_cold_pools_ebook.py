"""COZONE Studio v1.9.0 H02 verification suite:
1. MusicHubPage cold-switch (< 35ms) & lazy imports across music_downloader / page_music
   with full module __getattr__ + globals()-first monkeypatch.setattr compatibility.
2. AggregateDownloadQueue lazy ThreadPoolExecutor, post-close _get_http_session InterruptedError
   leak guard, and 8-entry LRU _sessions eviction closing outside lock.
3. MusicHubPage bounded OrderedDicts (_track_snapshots & _task_meta, 500 cap) + cleanup in
   _clear_completed_history and _dismiss_queue_dock; 0 #RRGGBB hex literals & tooltips <= 20 chars.
4. Floor duration truncation across free_music_hub & music_ytdlp_fallback (eliminating +1s drift),
   durable.atomic_write_text for free_music_covers.json, qing_gateway._SHARED 8-cap LRU outside-lock
   eviction + close_shared_gateways(), and atexit pool cleanup across all 5 session-pooled modules.
5. Durable atomic writes (durable._replace / durable._sync) & mkstemp fd_owned single-close
   protection across ebook_stream_reader (with EXDEV / winerror==17 fallback), ebook_exporter,
   ebook_pdf_exporter (preserving ExportWriteError on ENOSPC), and ebook_mobi.
"""
from __future__ import annotations

import ast
from collections import OrderedDict
import errno
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, Signal
from PySide6.QtWidgets import QApplication

from cozone.core import durable
from cozone.core import ebook_exporter as EE
from cozone.core import ebook_legado_engine as ELE
from cozone.core import ebook_mobi as EM
from cozone.core import ebook_pdf_exporter as EPE
from cozone.core import ebook_stream_reader as ESR
from cozone.core import free_music_hub as FMH
from cozone.core import music_downloader as MD
from cozone.core import music_ytdlp_fallback as MYF
from cozone.core import public_source_session as PSS
from cozone.core import qing_gateway as QG
from cozone.core import qing_music_provider as QMP
from cozone.core import settings as S
from cozone.core.aggregation_models import CatalogItem, DownloadOption, SearchPage
from cozone.core.audio_quality import AudioQuality
from cozone.core.ebook_ast import BookDocument, BookMetadata, ChapterNode
from cozone.core.free_music_hub import FreeMusicHub, FreeMusicTrack
from cozone.gui.studio import page_music as PM
from cozone.gui.studio.page_music import MusicHubPage
from tests import qt_helpers
from tests.test_v091_copy_guard import tooltip_violations
from tools import privacy_gate

ROOT = Path(__file__).resolve().parents[1]
PAGE_MUSIC_PATH = ROOT / "cozone" / "gui" / "studio" / "page_music.py"
OWNED_FILES: tuple[Path, ...] = (
    ROOT / "cozone" / "core" / "music_downloader.py",
    ROOT / "cozone" / "core" / "free_music_hub.py",
    ROOT / "cozone" / "core" / "music_ytdlp_fallback.py",
    ROOT / "cozone" / "core" / "qing_gateway.py",
    ROOT / "cozone" / "core" / "qing_music_provider.py",
    ROOT / "cozone" / "core" / "public_source_session.py",
    ROOT / "cozone" / "core" / "ebook_legado_engine.py",
    ROOT / "cozone" / "core" / "ebook_stream_reader.py",
    ROOT / "cozone" / "core" / "ebook_exporter.py",
    ROOT / "cozone" / "core" / "ebook_pdf_exporter.py",
    ROOT / "cozone" / "core" / "ebook_mobi.py",
    PAGE_MUSIC_PATH,
    Path(__file__).resolve(),
)
_HEX_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")


@pytest.fixture(scope="module")
def qapp(request) -> QApplication:
    return qt_helpers.qapp(request)


def _flush(app: QApplication, ticks: int = 4) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    for _ in range(ticks):
        app.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


class _StubHost(QObject):
    toast_requested = Signal(str)

    def __init__(self, tmp_path: Path) -> None:
        super().__init__()
        out_dir = tmp_path / "out"
        out_dir.mkdir(parents=True, exist_ok=True)
        self.s = S.Settings(out_dir=str(out_dir))
        self.toasts: list[str] = []
        self.toast_requested.connect(self.toasts.append)


def _make_track(idx: int, source: str = "qq") -> FreeMusicTrack:
    return FreeMusicTrack(
        track_id=f"{source}:{idx}",
        source=source,
        rid=str(idx),
        title=f"Song {idx}",
        artist=f"Singer {idx % 5}",
        album="Album V190",
        duration_s=215,
        cover_url="",
        source_label=source.upper(),
        quality_hint="FLAC",
    )


def _sample_book_doc(title: str = "耐久写入测试书") -> BookDocument:
    meta = BookMetadata(
        title=title,
        authors=("测试作者",),
        language="zh",
        format_hint="mobi",
    )
    body = "\n\n".join(
        f"第{i}段：山高月小，水落石出，清风徐来，水波不兴。" * 3 for i in range(1, 10)
    )
    chapters = [
        ChapterNode(index=0, title="第一章 启程", content_text=body),
        ChapterNode(index=1, title="第二章 归途", content_text=body),
    ]
    return BookDocument(metadata=meta, chapters=chapters)


# ---------------------------------------------------------------------------
# 0. Static Hygiene, Zero Hex Literals, Tooltips <= 20 & Privacy Gate
# ---------------------------------------------------------------------------


def test_h02_static_hygiene_zero_hex_tooltips_and_privacy_gate() -> None:
    needles = privacy_gate.words()
    for path in OWNED_FILES:
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM in {path.name}"
        assert b"\r" not in raw, f"CRLF in {path.name}"
        if needles:
            assert not privacy_gate.hit(path.name.encode("utf-8") + b"\n" + raw, needles), (
                f"privacy_gate hit in {path.name}"
            )

    pm_text = PAGE_MUSIC_PATH.read_text(encoding="utf-8")
    assert _HEX_RE.findall(pm_text) == [], f"Hex literal in page_music.py: {_HEX_RE.findall(pm_text)}"
    viols = tooltip_violations(PAGE_MUSIC_PATH, ast.parse(pm_text, filename="page_music.py"))
    assert viols == [], f"Tooltip > 20 chars in page_music.py: {viols}"


# ---------------------------------------------------------------------------
# 1. Lazy Imports, Cold-Switch < 35ms, & __getattr__ Monkeypatch Compatibility
# ---------------------------------------------------------------------------


def test_h02_lazy_imports_and_music_hub_page_cold_switch_under_35ms(tmp_path: Path) -> None:
    probe_script = """
import json
import sys
import time

# 1. Verify importing music_downloader loads ZERO heavy modules
import cozone.core.music_downloader as MD

heavy_mods = [
    "requests",
    "cozone.core.free_music_hub",
    "cozone.core.live_catalog",
    "cozone.core.music_artwork",
    "cozone.core.music_lyrics",
    "cozone.core.qing_gateway",
    "cozone.core.qing_music_provider",
]
eager_after_md = [m for m in heavy_mods if m in sys.modules]
assert MD.format_duration(125) == "02:05"
assert len(MD.MUSIC_QUALITY_TIERS) == 5
q0 = MD.AggregateDownloadQueue()
pool_is_none_on_init = (q0._pool is None)
q0.shutdown()

# 2. Pre-warm already-loaded Studio shell dependencies, then time cold switch to MusicHubPage
from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication
from cozone.core import settings as S
from cozone.core import search_history_store as _shs
from cozone.gui.studio import widgets as _w
from cozone.gui.studio.theme import studio_theme

app = QApplication([])
studio_theme.apply("obsidian", app=app)

class _Host(QObject):
    toast_requested = Signal(str)
    def __init__(self):
        super().__init__()
        self.s = S.Settings()

host = _Host()
eager_before_pm = [m for m in heavy_mods if m in sys.modules]

t0 = time.perf_counter()
import cozone.gui.studio.page_music as PM
t_import_ms = (time.perf_counter() - t0) * 1000.0

eager_after_pm_import = [m for m in heavy_mods if m in sys.modules]

# Measure MusicHubPage construction (best of 3 runs if first run warms Qt font metrics)
init_times = []
for _ in range(3):
    t1 = time.perf_counter()
    page = PM.MusicHubPage(host)
    dt = (time.perf_counter() - t1) * 1000.0
    init_times.append(dt)
    assert page._queue._pool is None
    page.shutdown()
    page.deleteLater()

eager_after_page_init = [m for m in heavy_mods if m in sys.modules]
print(json.dumps({
    "eager_after_md": eager_after_md,
    "pool_is_none_on_init": pool_is_none_on_init,
    "eager_before_pm": eager_before_pm,
    "eager_after_pm_import": eager_after_pm_import,
    "eager_after_page_init": eager_after_page_init,
    "t_import_ms": t_import_ms,
    "first_init_ms": init_times[0],
    "best_init_ms": min(init_times),
}))
"""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT)
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["COZONE_DATA_DIR"] = str(tmp_path / "cz_data")
    env["OMNIGRAB_DATA_DIR"] = str(tmp_path / "og_data")
    proc = subprocess.run(
        [sys.executable, "-c", probe_script],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"probe_script failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    assert data["eager_after_md"] == [], f"music_downloader eagerly loaded: {data['eager_after_md']}"
    assert data["pool_is_none_on_init"] is True
    assert data["eager_after_pm_import"] == [], f"page_music eagerly loaded: {data['eager_after_pm_import']}"
    assert data["eager_after_page_init"] == [], f"MusicHubPage.__init__ eagerly loaded: {data['eager_after_page_init']}"
    assert data["best_init_ms"] < 35.0, f"MusicHubPage init too slow: {data}"
    assert (data["t_import_ms"] + data["best_init_ms"]) < 35.0, f"MusicHubPage cold switch >= 35ms: {data}"


def test_h02_lazy_getattr_and_monkeypatch_compatibility(monkeypatch: pytest.MonkeyPatch) -> None:
    # Lazy resolution of submodules & symbols on MD and PM
    assert hasattr(MD, "music_artwork")
    assert hasattr(MD, "music_lyrics")
    assert callable(MD.is_kuwo_sycdn_host)
    assert callable(MD.is_kuwo_sycdn_san_error)
    assert callable(MD.is_tls_san_mismatch_error)
    assert callable(MD.kuwo_sycdn_http_fallback_url)
    assert MD.FreeMusicTrack is FreeMusicTrack
    assert PM.FreeMusicTrack is FreeMusicTrack

    with pytest.raises(AttributeError):
        _ = MD._nonexistent_v190_attr_
    with pytest.raises(AttributeError):
        _ = PM._nonexistent_v190_attr_

    # globals()-first lookup honors monkeypatch.setattr(MD, ...) & monkeypatch.setattr(PM, ...)
    monkeypatch.setattr(MD, "_is_playlist_input", lambda q: q == "patched-playlist")
    assert MD.is_playlist_or_album_query("patched-playlist") is True
    assert MD.is_playlist_or_album_query("https://music.163.com/#/playlist?id=1") is False

    fake_artwork = SimpleNamespace(
        inspect_image_info=lambda _b: ("image/png", 64, 64),
        normalize_lrc_lyrics=lambda s: f"NORM:{s}",
        fetch_cover_bytes=lambda *_a, **_kw: b"FAKE_COVER",
        fetch_track_lrc=lambda *_a, **_kw: "[00:01.00]fallback",
    )
    monkeypatch.setattr(MD, "music_artwork", fake_artwork)
    assert MD._detect_image_info(b"123") == ("image/png", 64, 64)

    created_tracks: list[dict] = []

    def _fake_track_ctor(**kwargs):
        created_tracks.append(kwargs)
        return FreeMusicTrack(**kwargs)

    monkeypatch.setattr(PM, "FreeMusicTrack", _fake_track_ctor)
    rec = {"record_id": "r1", "track_id": "qq:99", "source": "qq", "rid": "99", "title": "晴天", "artist": "周杰伦"}
    built = PM._track_from_history_record(rec)
    assert built.track_id == "qq:99"
    assert len(created_tracks) == 1


# ---------------------------------------------------------------------------
# 2. AggregateDownloadQueue Post-Close Seal & 8-Cap LRU _sessions Outside Lock
# ---------------------------------------------------------------------------


def test_h02_queue_lazy_pool_post_close_session_seal_and_lru_eviction_outside_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed_log: list[tuple[str, bool]] = []
    q = MD.AggregateDownloadQueue(max_workers=2)
    assert q._pool is None

    class _SpySession:
        def __init__(self, proxy: str | None) -> None:
            self.proxy = str(proxy or "")
            self.closed = False

        def close(self) -> None:
            # Probe from an auxiliary thread whether q._lock is currently held by the caller thread!
            can_acquire_elsewhere: list[bool] = []

            def _probe() -> None:
                got = q._lock.acquire(blocking=False)
                if got:
                    q._lock.release()
                can_acquire_elsewhere.append(got)

            t = threading.Thread(target=_probe)
            t.start()
            t.join(timeout=2.0)
            self.closed = True
            closed_log.append((self.proxy, bool(can_acquire_elsewhere and can_acquire_elsewhere[0])))

    monkeypatch.setattr(MD, "create_download_session", lambda proxy=None, **_kw: _SpySession(proxy))

    # Populate 8 sessions (proxies p0..p7)
    s0 = q._get_http_session("http://127.0.0.1:9000")
    for i in range(1, 8):
        q._get_http_session(f"http://127.0.0.1:900{i}")
    assert len(q._sessions) == 8
    assert isinstance(q._sessions, OrderedDict)

    # Touch p0 -> moves to MRU end; adding p8 and p9 must evict p1 and p2 OUTSIDE lock
    assert q._get_http_session("http://127.0.0.1:9000") is s0
    q._get_http_session("http://127.0.0.1:9008")
    q._get_http_session("http://127.0.0.1:9009")

    assert len(q._sessions) == 8
    assert "http://127.0.0.1:9000" in q._sessions
    assert "http://127.0.0.1:9001" not in q._sessions
    assert "http://127.0.0.1:9002" not in q._sessions
    assert closed_log == [
        ("http://127.0.0.1:9001", True),
        ("http://127.0.0.1:9002", True),
    ], f"Evicted sessions must be closed OUTSIDE q._lock: {closed_log}"

    # Shutdown closes remaining 8 sessions outside lock and seals _get_http_session
    closed_log.clear()
    q.shutdown()
    assert len(closed_log) == 8
    assert all(unlocked for _p, unlocked in closed_log)
    assert len(q._sessions) == 0

    with pytest.raises(InterruptedError, match="下载队列已关闭"):
        q._get_http_session(None)
    assert len(q._sessions) == 0

    # Simulate late worker entering _get_http_session right as shutdown flips _closed = True
    q2 = MD.AggregateDownloadQueue(max_workers=1)
    tr = _make_track(77)
    rec = MD._QueueRecord(
        task_id="late_worker_1",
        track=tr,
        requested_quality="lossless",
        dest_dir=tmp_path,
        skip_existing=True,
        organize_by_artist=False,
        embed_metadata=False,
        fetch_cover=False,
    )
    q2._records[rec.task_id] = rec

    def _close_on_proxy_fetch() -> str | None:
        q2._closed = True
        return "http://127.0.0.1:9999"

    q2._proxy_getter = _close_on_proxy_fetch
    q2._run_task(rec)
    assert rec.state == "cancelled"
    assert len(q2._sessions) == 0
    q2.shutdown()


# ---------------------------------------------------------------------------
# 3. MusicHubPage Bounded _track_snapshots / _task_meta (500 Cap & Cleanups)
# ---------------------------------------------------------------------------


def test_h02_page_music_bounded_task_caches_and_history_cleanups(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_root = tmp_path / "app_cfg"
    app_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(PM, "_cozone_app_dir", lambda: app_root)

    host = _StubHost(tmp_path)
    page = MusicHubPage(host)
    try:
        assert isinstance(page._track_snapshots, OrderedDict)
        assert isinstance(page._task_meta, OrderedDict)

        seq = {"n": 0}

        def _stub_enqueue(track, **_kw):
            seq["n"] += 1
            return f"tid_{seq['n']:04d}"

        monkeypatch.setattr(page._queue, "enqueue", _stub_enqueue)

        # Enqueue 10 active tracks first, then 550 terminal completed/failed tracks (total 560 > 500)
        active_tracks = [_make_track(i, source="qq") for i in range(10)]
        for tr in active_tracks:
            tid = page._enqueue_track(tr, "lossless")
            assert tid is not None
            page._on_task_update(
                MD.DownloadTaskSnapshot(
                    task_id=tid,
                    track=tr,
                    requested_quality="lossless",
                    state="downloading",
                    stage_text="下载中 50%",
                )
            )

        for i in range(10, 560):
            tr = _make_track(i, source="wy")
            tid = page._enqueue_track(tr, "lossless")
            assert tid is not None
            st = "failed" if i == 559 else ("skipped" if i == 558 else "done")
            page._on_task_update(
                MD.DownloadTaskSnapshot(
                    task_id=tid,
                    track=tr,
                    requested_quality="lossless",
                    state=st,
                    stage_text="完成",
                )
            )

        assert len(page._track_snapshots) == 500
        assert len(page._task_meta) == 500
        # Active tracks must NOT be evicted when terminal entries are available to prune
        for tr in active_tracks:
            assert tr.track_id in page._track_snapshots
            assert page._track_snapshots[tr.track_id].task_id in page._task_meta
        # Oldest terminal tracks (10..69) were pruned
        assert "wy:10" not in page._track_snapshots
        assert "wy:559" in page._track_snapshots
        assert "wy:558" in page._track_snapshots

        # _clear_completed_history removes "done" & "skipped" snapshots/meta, keeping active & "failed"
        page._clear_completed_history()
        remaining_states = {s.state for s in page._track_snapshots.values()}
        assert "done" not in remaining_states
        assert "skipped" not in remaining_states
        assert "failed" in remaining_states
        assert "downloading" in remaining_states
        assert len(page._track_snapshots) == 11  # 10 active + 1 failed
        assert len(page._task_meta) == 11

        # _dismiss_queue_dock removes all terminal ("failed" too), keeping only active tasks
        page._dismiss_queue_dock()
        assert len(page._track_snapshots) == 10
        assert len(page._task_meta) == 10
        assert all(s.state == "downloading" for s in page._track_snapshots.values())
    finally:
        page.shutdown()
        page.deleteLater()
        _flush(qapp)


# ---------------------------------------------------------------------------
# 4. Duration Floor Truncation, Cover Cache durable.atomic_write_text & atexit
# ---------------------------------------------------------------------------


def test_h02_duration_floor_truncation_and_cover_cache_durable_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 4a. free_music_hub._catalog_item_to_track floor truncation (269.7 -> 269, not 270)
    cat_item = CatalogItem(
        provider_id="qing_tx",
        item_id="0039MnYb0qxYhV",
        title="晴天",
        kind="music",
        creators=("周杰伦",),
        album="叶惠美",
        duration=269.85,
    )
    track = FMH._catalog_item_to_track(cat_item)
    assert track is not None
    assert track.duration_s == 269

    # 4b. free_music_hub iTunes trackTimeMillis floor truncation (269850 ms -> 269 s, not 270 s)
    hub = FreeMusicHub(
        registry=SimpleNamespace(providers=lambda: []),
        cache_path=tmp_path / "free_music_covers.json",
        hydrate_covers=False,
    )
    itunes_payload = {
        "results": [
            {
                "trackId": 12345678,
                "trackName": "晴天",
                "artistName": "周杰伦",
                "collectionName": "叶惠美",
                "trackTimeMillis": 269999,
                "previewUrl": "",
            }
        ]
    }
    it_tracks = hub.search_public_metadata(
        "晴天",
        sources=("itunes",),
        limit=5,
        http_get=lambda *_a, **_kw: itunes_payload,
    )
    assert len(it_tracks) == 1
    assert it_tracks[0].duration_s == 269

    # 4c. music_ytdlp_fallback._resolve_via_bili_provider_direct floor truncation
    class _FakeBiliProvider:
        def search(self, *_a, **_kw):
            # Item 1 has duration 64.9 -> floor 64 (< MIN_FULL_TRACK_DURATION_S=65, rejected!)
            # Item 2 has duration 245.9 -> floor 245 (accepted, duration_s == 245!)
            items = (
                CatalogItem(provider_id="bili", item_id="BV1short0000", title="晴天 片段", kind="music", duration=64.9),
                CatalogItem(provider_id="bili", item_id="BV1full00000", title="周杰伦 晴天", kind="music", duration=245.9),
            )
            return SearchPage(provider_id="bili", items=items)

        def detail(self, item, **_kw):
            assert item.item_id == "BV1full00000"
            return [
                DownloadOption(
                    provider_id="bili",
                    item_id="BV1full00000",
                    option_id="flac",
                    title="Hi-Res",
                    url="https://upos-sz-mirrorcos.bilivideo.com/upgcxcode/test.flac",
                    format="flac",
                    availability="public",
                    quality=AudioQuality(codec="flac", bitrate=900000, lossless=True),
                )
            ]

        def close(self) -> None:
            return None

    monkeypatch.setattr(MYF, "BilibiliMusicProvider", _FakeBiliProvider)
    monkeypatch.setattr(MYF, "is_safe_public_media_url", lambda _u: True)
    monkeypatch.setattr(MYF, "ensure_bili_header_proxy_url", lambda u, **_kw: u)

    resolved_bili = MYF._resolve_via_bili_provider_direct("晴天", "周杰伦", duration_hint_s=245)
    assert resolved_bili is not None
    assert resolved_bili["duration_s"] == 245

    # 4d. free_music_covers.json saved via durable.atomic_write_text
    atomic_calls: list[Path] = []
    real_atomic_write = durable.atomic_write_text

    def _spy_atomic_write(path, text, **kwargs):
        atomic_calls.append(Path(path))
        return real_atomic_write(path, text, **kwargs)

    monkeypatch.setattr(durable, "atomic_write_text", _spy_atomic_write)
    hub._set_cached_cover("card_1", "https://y.gtimg.cn/music/photo_new/T002R500x500M000test.jpg")
    hub._save_disk_cover_cache()
    assert atomic_calls == [tmp_path / "free_music_covers.json"]
    saved_covers = json.loads((tmp_path / "free_music_covers.json").read_text(encoding="utf-8"))
    assert "card_1" in saved_covers


def test_h02_qing_gateway_lru_8_cap_and_5_module_atexit_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    QG.close_shared_gateways()
    assert isinstance(QG._SHARED, OrderedDict)

    closed_gateways: list[tuple[str | None, bool]] = []
    orig_close = QG.QingGateway.close

    def _spy_gw_close(self) -> None:
        closed_gateways.append((self.proxy, not QG._SHARED_LOCK.locked()))
        orig_close(self)

    monkeypatch.setattr(QG.QingGateway, "close", _spy_gw_close)

    g0 = QG.shared_gateway("http://127.0.0.1:7000")
    for i in range(1, 8):
        QG.shared_gateway(f"http://127.0.0.1:700{i}")
    assert len(QG._SHARED) == 8

    # Touch g0 so LRU keeps g0 and evicts g1, g2 outside _SHARED_LOCK
    assert QG.shared_gateway("http://127.0.0.1:7000") is g0
    QG.shared_gateway("http://127.0.0.1:7008")
    QG.shared_gateway("http://127.0.0.1:7009")
    assert len(QG._SHARED) == 8
    assert "http://127.0.0.1:7000" in QG._SHARED
    assert "http://127.0.0.1:7001" not in QG._SHARED
    assert "http://127.0.0.1:7002" not in QG._SHARED
    assert closed_gateways == [
        ("http://127.0.0.1:7001", True),
        ("http://127.0.0.1:7002", True),
    ]

    # Idempotent close_shared_gateways()
    closed_gateways.clear()
    assert QG.close_shared_gateways() == 8
    assert all(unlocked for _p, unlocked in closed_gateways)
    assert QG.close_shared_gateways() == 0

    # Idempotent direct cleanup functions across the other 4 modules
    FMH.get_music_hub_session()
    assert FMH.close_music_hub_sessions() == 1
    assert FMH.close_music_hub_sessions() == 0

    QMP.get_qing_http_session()
    assert QMP.close_qing_http_sessions() == 1
    assert QMP.close_qing_http_sessions() == 0

    PSS.get_public_http_session("https://api.bilibili.com/x/web-interface/view")
    assert PSS.close_public_sessions() == 1
    assert PSS.close_public_sessions() == 0

    ELE.get_pooled_http_session("https://books.example.org/ch1.html")
    assert len(ELE.pooled_http_session_keys()) == 1
    ELE.clear_pooled_http_sessions()
    assert ELE.pooled_http_session_keys() == []
    ELE.clear_pooled_http_sessions()
    assert ELE.pooled_http_session_keys() == []

    # Subprocess end-to-end verification that real Python interpreter exit invokes all 5 atexit handlers
    marker_file = tmp_path / "atexit_report.json"
    atexit_probe = f"""
import atexit
import json
from pathlib import Path

closed_events = []
report_path = Path({str(marker_file)!r})

# Register BEFORE importing the 5 modules: atexit is LIFO, so this runs AFTER all 5 module cleanups!
def _verify_after_module_atexits():
    report_path.write_text(json.dumps({{
        "closed_events": sorted(closed_events),
        "qg_len": len(QG._SHARED),
        "fmh_len": len(FMH._HUB_SHARED_SESSIONS),
        "qmp_len": len(QMP._QING_SHARED_SESSIONS),
        "pss_len": PSS.public_session_pool_stats()["active_host_pools"],
        "ele_len": len(ELE._HOST_SESSION_POOLS),
    }}), encoding="utf-8")

atexit.register(_verify_after_module_atexits)

from cozone.core import qing_gateway as QG
from cozone.core import free_music_hub as FMH
from cozone.core import qing_music_provider as QMP
from cozone.core import public_source_session as PSS
from cozone.core import ebook_legado_engine as ELE

class _MarkerSession:
    def __init__(self, tag):
        self.tag = tag
        self.headers = {{}}
    def close(self):
        closed_events.append(self.tag)

QG._SHARED["p"] = _MarkerSession("qg")
FMH._HUB_SHARED_SESSIONS["p"] = _MarkerSession("fmh")
QMP._QING_SHARED_SESSIONS["p"] = _MarkerSession("qmp")
PSS._PUBLIC_HTTP_SESSIONS[("example.org", "")] = _MarkerSession("pss")
ELE._HOST_SESSION_POOLS[("https", "example.org", 443, "")] = _MarkerSession("ele")
"""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT)
    subprocess.run([sys.executable, "-c", atexit_probe], env=env, timeout=20, check=True)
    report = json.loads(marker_file.read_text(encoding="utf-8"))
    assert report == {
        "closed_events": ["ele", "fmh", "pss", "qg", "qmp"],
        "qg_len": 0,
        "fmh_len": 0,
        "qmp_len": 0,
        "pss_len": 0,
        "ele_len": 0,
    }


# ---------------------------------------------------------------------------
# 5. Durable Atomic Writes, EXDEV/ENOSPC Contracts & mkstemp fd_owned Safety
# ---------------------------------------------------------------------------


def test_h02_ebook_stream_reader_durable_replace_and_exdev_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(durable, "_sleep", lambda _s: None)
    real_replace = os.replace

    # 5a. _atomic_write_bytes retries transient WinError 32 via durable._replace
    flaky_count = {"n": 0}

    def _flaky_replace(src, dst):
        flaky_count["n"] += 1
        if flaky_count["n"] <= 2:
            err = PermissionError(errno.EACCES, "Sharing violation")
            err.winerror = 32  # type: ignore[attr-defined]
            raise err
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", _flaky_replace)
    out1 = ESR._atomic_write_bytes(tmp_path / "ch_0001.json", b'{"ok":true}')
    assert out1.read_bytes() == b'{"ok":true}'
    assert flaky_count["n"] == 3

    # 5b. _atomic_move_file cross-drive EXDEV and winerror==17 fallback + retry on sibling replace
    for use_winerror_17 in (False, True):
        src_file = tmp_path / f"src_{int(use_winerror_17)}.epub"
        dst_file = tmp_path / "sub" / f"dst_{int(use_winerror_17)}.epub"
        src_file.write_bytes(b"EPUB_PAYLOAD_12345")
        calls = {"n": 0}

        def _cross_drive_replace(s, d, _w17=use_winerror_17, _c=calls):
            _c["n"] += 1
            if _c["n"] == 1:
                if _w17:
                    err = OSError("Cross-drive move")
                    err.winerror = 17  # type: ignore[attr-defined]
                    raise err
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            if _c["n"] == 2:
                busy = PermissionError(errno.EACCES, "AV scan busy")
                busy.winerror = 32  # type: ignore[attr-defined]
                raise busy
            return real_replace(s, d)

        monkeypatch.setattr(os, "replace", _cross_drive_replace)
        moved = ESR._atomic_move_file(src_file, dst_file)
        assert moved == dst_file
        assert dst_file.read_bytes() == b"EPUB_PAYLOAD_12345"
        assert not src_file.exists()
        assert calls["n"] == 3
        assert list(dst_file.parent.glob("*.tmp")) == []


def test_h02_ebook_exporter_pdf_exporter_and_mobi_durable_replace_enospc_and_fd_owned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(durable, "_sleep", lambda _s: None)
    real_replace = os.replace

    # 5c. ebook_exporter: when os.link is unsupported, _publish_owned_temp commits via durable._replace
    monkeypatch.setattr(os, "link", lambda *_a, **_kw: (_ for _ in ()).throw(OSError(errno.EXDEV, "no hardlink")))
    exp_tries = {"n": 0}

    def _flaky_exp_replace(src, dst):
        exp_tries["n"] += 1
        if exp_tries["n"] <= 2:
            busy = PermissionError(errno.EACCES, "Defender lock")
            busy.winerror = 32  # type: ignore[attr-defined]
            raise busy
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", _flaky_exp_replace)
    txt_out = EE.export_txt(_sample_book_doc(), tmp_path / "exp.txt")
    assert txt_out.is_file() and txt_out.stat().st_size > 32
    assert exp_tries["n"] == 3

    # ebook_exporter._owned_sibling_temp fd_owned single-close protection on setup error
    closed_fds: list[int] = []
    real_close = os.close

    def _tracking_close(fd: int) -> None:
        closed_fds.append(fd)
        real_close(fd)

    monkeypatch.setattr(os, "close", _tracking_close)
    real_mkstemp = tempfile.mkstemp
    allocated_tmp: list[tuple[int, Path]] = []

    def _spy_mkstemp(*args, **kwargs):
        fd, name = real_mkstemp(*args, **kwargs)
        allocated_tmp.append((fd, Path(name)))
        return fd, name

    monkeypatch.setattr(tempfile, "mkstemp", _spy_mkstemp)
    monkeypatch.setattr(EE, "_OwnedTempHandle", lambda **_kw: (_ for _ in ()).throw(RuntimeError("ctor boom")))
    with pytest.raises(RuntimeError, match="ctor boom"):
        with EE._owned_sibling_temp(tmp_path / "boom.txt"):
            pass
    fd_exp, path_exp = allocated_tmp[-1]
    assert closed_fds.count(fd_exp) == 1
    assert not path_exp.exists()
    monkeypatch.undo()

    # 5d. ebook_pdf_exporter.atomic_write_export_bytes: durable._replace retry, ENOSPC -> ExportWriteError, fd_owned
    monkeypatch.setattr(durable, "_sleep", lambda _s: None)
    pdf_tries = {"n": 0}

    def _flaky_pdf_replace(src, dst):
        pdf_tries["n"] += 1
        if pdf_tries["n"] == 1:
            busy = PermissionError(errno.EACCES, "Busy")
            busy.winerror = 32  # type: ignore[attr-defined]
            raise busy
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", _flaky_pdf_replace)
    pdf_target = EPE.atomic_write_export_bytes(b"%PDF-1.4\nhello\n%%EOF\n", tmp_path / "doc.pdf")
    assert pdf_target.is_file()
    assert pdf_tries["n"] == 2

    # ENOSPC during durable._replace translates to ExportWriteError(errno.ENOSPC) & cleans temp file
    existing_pdf = tmp_path / "keep.pdf"
    existing_pdf.write_bytes(b"%PDF-1.4\nORIGINAL\n%%EOF\n")
    monkeypatch.setattr(
        os,
        "replace",
        lambda *_a: (_ for _ in ()).throw(OSError(errno.ENOSPC, "No space left on device")),
    )
    with pytest.raises(EPE.ExportWriteError) as exc_info:
        EPE.atomic_write_export_bytes(b"%PDF-1.4\nNEWDATA\n%%EOF\n", existing_pdf)
    assert exc_info.value.errno == errno.ENOSPC
    assert existing_pdf.read_bytes() == b"%PDF-1.4\nORIGINAL\n%%EOF\n"
    assert list(tmp_path.glob("*.tmp")) == []
    monkeypatch.setattr(os, "replace", real_replace)

    # fd_owned protection in ebook_pdf_exporter when os.fdopen fails vs when validator fails after fdopen
    pdf_closed_fds: list[int] = []
    pdf_alloc: list[tuple[int, Path]] = []
    monkeypatch.setattr(
        tempfile,
        "mkstemp",
        lambda *a, **k: (lambda r: (pdf_alloc.append((r[0], Path(r[1]))), r)[1])(real_mkstemp(*a, **k)),
    )
    monkeypatch.setattr(os, "close", lambda fd: (pdf_closed_fds.append(fd), real_close(fd))[1])
    monkeypatch.setattr(os, "fdopen", lambda *_a, **_kw: (_ for _ in ()).throw(OSError(errno.EINVAL, "fdopen fail")))
    with pytest.raises(OSError, match="fdopen fail"):
        EPE.atomic_write_export_bytes(b"%PDF-1.4\ntest\n%%EOF\n", tmp_path / "fdopen_fail.pdf")
    fd_pdf1, p_pdf1 = pdf_alloc[-1]
    assert pdf_closed_fds.count(fd_pdf1) == 1, "fd must be closed once when os.fdopen fails"
    assert not p_pdf1.exists()

    # Validator failure AFTER os.fdopen closed the file must NOT call os.close(fd) a second time
    monkeypatch.undo()
    val_closed_fds: list[int] = []
    val_alloc: list[tuple[int, Path]] = []
    monkeypatch.setattr(
        tempfile,
        "mkstemp",
        lambda *a, **k: (lambda r: (val_alloc.append((r[0], Path(r[1]))), r)[1])(real_mkstemp(*a, **k)),
    )
    monkeypatch.setattr(os, "close", lambda fd: (val_closed_fds.append(fd), real_close(fd))[1])
    with pytest.raises(ValueError, match="bad pdf"):
        EPE.atomic_write_export_bytes(
            b"%PDF-1.4\ntest\n%%EOF\n",
            tmp_path / "val_fail.pdf",
            validator=lambda _p: (_ for _ in ()).throw(ValueError("bad pdf")),
        )
    fd_pdf2, p_pdf2 = val_alloc[-1]
    assert val_closed_fds.count(fd_pdf2) == 0, "os.close must NOT double-close fd after os.fdopen context exits"
    assert not p_pdf2.exists()
    monkeypatch.undo()

    # 5e. ebook_mobi: durable._sync called before close, durable._replace retry, and fd_owned safety
    monkeypatch.setattr(durable, "_sleep", lambda _s: None)
    sync_calls: list[int] = []
    real_sync = durable._sync
    monkeypatch.setattr(durable, "_sync", lambda fd: (sync_calls.append(fd), real_sync(fd))[1])

    mobi_tries = {"n": 0}

    def _flaky_mobi_replace(src, dst):
        mobi_tries["n"] += 1
        if mobi_tries["n"] == 1:
            busy = PermissionError(errno.EACCES, "Busy")
            busy.winerror = 32  # type: ignore[attr-defined]
            raise busy
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", _flaky_mobi_replace)
    mobi_path = EM.export_mobi(_sample_book_doc(), tmp_path / "book.mobi")
    assert mobi_path.is_file() and mobi_path.stat().st_size > 256
    assert len(sync_calls) == 1
    assert mobi_tries["n"] == 2

    # fd_owned safety in ebook_mobi when os.fdopen raises
    monkeypatch.setattr(os, "replace", real_replace)
    mobi_closed: list[int] = []
    mobi_alloc: list[tuple[int, Path]] = []
    monkeypatch.setattr(
        tempfile,
        "mkstemp",
        lambda *a, **k: (lambda r: (mobi_alloc.append((r[0], Path(r[1]))), r)[1])(real_mkstemp(*a, **k)),
    )
    monkeypatch.setattr(os, "close", lambda fd: (mobi_closed.append(fd), real_close(fd))[1])
    monkeypatch.setattr(os, "fdopen", lambda *_a, **_kw: (_ for _ in ()).throw(OSError(errno.EINVAL, "mobi fdopen fail")))
    with pytest.raises(OSError, match="mobi fdopen fail"):
        EM.export_mobi(_sample_book_doc(), tmp_path / "fail.mobi")
    fd_mobi, p_mobi = mobi_alloc[-1]
    assert mobi_closed.count(fd_mobi) == 1
    assert not p_mobi.exists()
