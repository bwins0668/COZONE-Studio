"""v1.9.0 H03 regression suite: Cinema 3-hop SSRF redirect defense, durable JSON replace,
page_cinema cold-boot lazy imports + monkeypatch compatibility, worker teardown & hero theme dedup."""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest
from PySide6.QtWidgets import QApplication

from cozone.core import cinema_curated, cinema_providers, cinema_sources, durable
from cozone.core.cinema_models import CinemaItem, PlayEpisode, PlayRoute
from cozone.core.settings import Settings
from cozone.gui import qthreads
from cozone.gui.studio import cinema_poster_wall, cinema_sources_dialog, page_cinema
from cozone.gui.studio.theme import studio_theme

REPO_ROOT = Path(__file__).resolve().parents[1]

SSRF_TARGETS: tuple[str, ...] = (
    "http://127.0.0.1:8080/internal.m3u8",
    "http://169.254.169.254/latest/meta-data/iam/security-credentials/",
    "http://10.0.0.1/private.ts",
)


@pytest.fixture()
def qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _flush_qt(app: QApplication, rounds: int = 4) -> None:
    for _ in range(rounds):
        app.processEvents()


class _FakeResponse:
    def __init__(
        self,
        *,
        status_code: int = 200,
        url: str = "",
        headers: dict[str, str] | None = None,
        body: bytes = b"",
        history: list[Any] | None = None,
    ) -> None:
        self.status_code = status_code
        self.url = url
        self.headers = dict(headers or {})
        self._body = body
        self.history = list(history or [])
        self.closed = False
        self.body_read = False

    def iter_content(self, chunk_size: int = 12288):
        self.body_read = True
        if self._body:
            for idx in range(0, len(self._body), max(1, chunk_size)):
                yield self._body[idx : idx + chunk_size]

    def close(self) -> None:
        self.closed = True


class _FakeSession:
    def __init__(self, handler) -> None:
        self._handler = handler
        self.requested_urls: list[str] = []
        self.allow_redirects_flags: list[bool | None] = []

    def get(self, url: str, **kwargs) -> _FakeResponse:
        self.requested_urls.append(url)
        self.allow_redirects_flags.append(kwargs.get("allow_redirects"))
        return self._handler(url, kwargs)


# ==============================================================================
# 1. verify_stream_url 3-Hop SSRF Redirect & Target Validation
# ==============================================================================


@pytest.mark.parametrize("ssrf_url", SSRF_TARGETS)
def test_verify_stream_url_blocks_primary_redirect_to_ssrf_without_contacting_target(
    monkeypatch: pytest.MonkeyPatch,
    ssrf_url: str,
) -> None:
    start_url = "https://cdn-public.example.org/live/master.m3u8"
    hop_resp = _FakeResponse(
        status_code=302,
        url=start_url,
        headers={"Location": ssrf_url},
    )

    def _handle(url: str, _kw: dict[str, Any]) -> _FakeResponse:
        if url == start_url:
            return hop_resp
        raise AssertionError(f"SSRF target must never be requested: {url}")

    fake_sess = _FakeSession(_handle)
    monkeypatch.setattr(cinema_providers, "_get_pooled_session", lambda _proxy=None: fake_sess)

    assert cinema_providers.verify_stream_url(start_url) is False
    assert fake_sess.requested_urls == [start_url]
    assert fake_sess.allow_redirects_flags == [False]
    assert hop_resp.closed is True
    assert hop_resp.body_read is False


@pytest.mark.parametrize("ssrf_url", SSRF_TARGETS)
@pytest.mark.parametrize("via_history", [False, True])
def test_verify_stream_url_blocks_mocked_post_redirect_primary_history_and_final_url(
    monkeypatch: pytest.MonkeyPatch,
    ssrf_url: str,
    via_history: bool,
) -> None:
    start_url = "https://cdn-public.example.org/vod/movie.mp4"
    resp = _FakeResponse(
        status_code=206,
        url="https://cdn-edge.example.org/vod/movie.mp4" if via_history else ssrf_url,
        headers={"Content-Type": "video/mp4"},
        body=b"\x00\x00\x00\x18ftypmp42",
        history=[SimpleNamespace(url=ssrf_url, headers={})] if via_history else [],
    )
    fake_sess = _FakeSession(lambda _u, _kw: resp)
    monkeypatch.setattr(cinema_providers, "_get_pooled_session", lambda _proxy=None: fake_sess)

    assert cinema_providers.verify_stream_url(start_url) is False
    assert resp.closed is True
    assert resp.body_read is False


@pytest.mark.parametrize("ssrf_url", SSRF_TARGETS)
def test_verify_stream_url_blocks_hls_child_playlist_direct_and_redirect_ssrf(
    monkeypatch: pytest.MonkeyPatch,
    ssrf_url: str,
) -> None:
    master_url = "https://cdn-public.example.org/hls/master.m3u8"

    # Case A: Master playlist points child directly at SSRF URL -> child never fetched
    direct_master = _FakeResponse(
        status_code=200,
        url=master_url,
        headers={"Content-Type": "application/vnd.apple.mpegurl"},
        body=f"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=2000000\n{ssrf_url}\n".encode("utf-8"),
    )
    sess_direct = _FakeSession(lambda u, _kw: direct_master if u == master_url else (_ for _ in ()).throw(AssertionError(u)))
    monkeypatch.setattr(cinema_providers, "_get_pooled_session", lambda _proxy=None: sess_direct)
    assert cinema_providers.verify_stream_url(master_url) is False
    assert sess_direct.requested_urls == [master_url]
    assert direct_master.closed is True

    # Case B: Child playlist URL is public, but redirects via 302 to SSRF target -> SSRF target never fetched
    child_url = "https://cdn-public.example.org/hls/1080p/index.m3u8"
    redir_master = _FakeResponse(
        status_code=200,
        url=master_url,
        headers={"Content-Type": "application/vnd.apple.mpegurl"},
        body=b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=2000000\n1080p/index.m3u8\n",
    )
    child_302 = _FakeResponse(
        status_code=302,
        url=child_url,
        headers={"Location": ssrf_url},
    )

    def _handle_redir(u: str, _kw: dict[str, Any]) -> _FakeResponse:
        if u == master_url:
            return redir_master
        if u == child_url:
            return child_302
        raise AssertionError(f"SSRF child redirect target must not be contacted: {u}")

    sess_redir = _FakeSession(_handle_redir)
    monkeypatch.setattr(cinema_providers, "_get_pooled_session", lambda _proxy=None: sess_redir)
    assert cinema_providers.verify_stream_url(master_url) is False
    assert sess_redir.requested_urls == [master_url, child_url]
    assert child_302.closed is True

    # Case C: Mocked session returns 200 on child with rc.url / rc.history tainted by SSRF URL
    master_mock = _FakeResponse(
        status_code=200,
        url=master_url,
        headers={"Content-Type": "application/vnd.apple.mpegurl"},
        body=b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=2000000\n1080p/index.m3u8\n",
    )
    child_tainted = _FakeResponse(
        status_code=200,
        url=ssrf_url,
        headers={"Content-Type": "application/vnd.apple.mpegurl"},
        body=b"#EXTM3U\n#EXTINF:4.0,\nseg0.ts\n",
    )
    sess_tainted = _FakeSession(lambda u, _kw: master_mock if u == master_url else child_tainted)
    monkeypatch.setattr(cinema_providers, "_get_pooled_session", lambda _proxy=None: sess_tainted)
    assert cinema_providers.verify_stream_url(master_url) is False
    assert child_tainted.closed is True
    assert child_tainted.body_read is False


@pytest.mark.parametrize("ssrf_url", SSRF_TARGETS)
def test_verify_stream_url_blocks_hls_segment_direct_and_redirect_ssrf(
    monkeypatch: pytest.MonkeyPatch,
    ssrf_url: str,
) -> None:
    media_url = "https://cdn-public.example.org/hls/media.m3u8"

    # Case A: Media playlist points first segment directly at SSRF URL -> segment never fetched
    direct_media = _FakeResponse(
        status_code=200,
        url=media_url,
        headers={"Content-Type": "application/vnd.apple.mpegurl"},
        body=f"#EXTM3U\n#EXTINF:6.0,\n{ssrf_url}\n".encode("utf-8"),
    )
    sess_direct = _FakeSession(lambda u, _kw: direct_media if u == media_url else (_ for _ in ()).throw(AssertionError(u)))
    monkeypatch.setattr(cinema_providers, "_get_pooled_session", lambda _proxy=None: sess_direct)
    assert cinema_providers.verify_stream_url(media_url) is False
    assert sess_direct.requested_urls == [media_url]
    assert direct_media.closed is True

    # Case B: Segment URL is public, but redirects via 307 to SSRF target -> SSRF target never fetched
    seg_url = "https://cdn-public.example.org/hls/seg000.ts"
    redir_media = _FakeResponse(
        status_code=200,
        url=media_url,
        headers={"Content-Type": "application/vnd.apple.mpegurl"},
        body=b"#EXTM3U\n#EXTINF:6.0,\nseg000.ts\n",
    )
    seg_307 = _FakeResponse(
        status_code=307,
        url=seg_url,
        headers={"Location": ssrf_url},
    )

    def _handle_seg_redir(u: str, _kw: dict[str, Any]) -> _FakeResponse:
        if u == media_url:
            return redir_media
        if u == seg_url:
            return seg_307
        raise AssertionError(f"SSRF segment redirect target must not be contacted: {u}")

    sess_redir = _FakeSession(_handle_seg_redir)
    monkeypatch.setattr(cinema_providers, "_get_pooled_session", lambda _proxy=None: sess_redir)
    assert cinema_providers.verify_stream_url(media_url) is False
    assert sess_redir.requested_urls == [media_url, seg_url]
    assert seg_307.closed is True

    # Case C: Mocked session returns 206 on segment with rs.history tainted by SSRF hop
    media_mock = _FakeResponse(
        status_code=200,
        url=media_url,
        headers={"Content-Type": "application/vnd.apple.mpegurl"},
        body=b"#EXTM3U\n#EXTINF:6.0,\nseg000.ts\n",
    )
    seg_tainted = _FakeResponse(
        status_code=206,
        url=seg_url,
        body=b"\x47" * 188,
        history=[SimpleNamespace(url="https://edge.example.org/hop", headers={"Location": ssrf_url})],
    )
    sess_tainted = _FakeSession(lambda u, _kw: media_mock if u == media_url else seg_tainted)
    monkeypatch.setattr(cinema_providers, "_get_pooled_session", lambda _proxy=None: sess_tainted)
    assert cinema_providers.verify_stream_url(media_url) is False
    assert seg_tainted.closed is True
    assert seg_tainted.body_read is False


def test_verify_stream_url_allows_legitimate_public_3hop_redirects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    u_master_1 = "https://vod1.example.org/play/master.m3u8"
    u_master_2 = "https://vod2.example.org/hls/master.m3u8"
    u_child_1 = "https://vod2.example.org/hls/hd/index.m3u8"
    u_child_2 = "https://vod3.example.org/stream/hd/index.m3u8"
    u_seg_1 = "https://vod3.example.org/stream/hd/0001.ts"
    u_seg_2 = "https://cdn-ts.example.org/chunks/0001.ts"

    responses = {
        u_master_1: _FakeResponse(status_code=302, url=u_master_1, headers={"Location": u_master_2}),
        u_master_2: _FakeResponse(
            status_code=200,
            url=u_master_2,
            headers={"Content-Type": "application/vnd.apple.mpegurl"},
            body=b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=3000000\nhd/index.m3u8\n",
        ),
        u_child_1: _FakeResponse(status_code=301, url=u_child_1, headers={"Location": u_child_2}),
        u_child_2: _FakeResponse(
            status_code=200,
            url=u_child_2,
            headers={"Content-Type": "application/vnd.apple.mpegurl"},
            body=b"#EXTM3U\n#EXTINF:5.0,\n0001.ts\n",
        ),
        u_seg_1: _FakeResponse(status_code=302, url=u_seg_1, headers={"Location": u_seg_2}),
        u_seg_2: _FakeResponse(status_code=206, url=u_seg_2, headers={"Content-Type": "video/mp2t"}, body=b"\x47" * 188),
    }

    fake_sess = _FakeSession(lambda u, _kw: responses[u])
    monkeypatch.setattr(cinema_providers, "_get_pooled_session", lambda _proxy=None: fake_sess)

    assert cinema_providers.verify_stream_url(u_master_1) is True
    assert fake_sess.requested_urls == [u_master_1, u_master_2, u_child_1, u_child_2, u_seg_1, u_seg_2]
    assert all(r.closed for r in responses.values())


# ==============================================================================
# 2. cinema_sources._atomic_write_validated_json durable._replace retry
# ==============================================================================


def test_atomic_write_validated_json_uses_durable_replace_with_gui_retries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dest = tmp_path / "cinema_sources.json"
    payload = json.dumps({"schema": 8, "sources": [{"id": "s1"}]}, ensure_ascii=False)

    replace_calls: list[tuple[Path, Path, int, float]] = []
    real_os_replace = os.replace
    attempts = 0

    def _flaky_os_replace(src, dst) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            err = PermissionError("sharing violation")
            err.winerror = 32  # type: ignore[attr-defined]
            raise err
        real_os_replace(src, dst)

    orig_durable_replace = durable._replace

    def _spy_durable_replace(tmp, path, retries, max_wait) -> None:
        replace_calls.append((Path(tmp), Path(path), retries, max_wait))
        orig_durable_replace(tmp, path, retries, max_wait)

    monkeypatch.setattr(durable, "_sleep", lambda _s: None)
    monkeypatch.setattr(durable, "_replace", _spy_durable_replace)
    monkeypatch.setattr(os, "replace", _flaky_os_replace)

    out = cinema_sources._atomic_write_validated_json(
        dest,
        payload,
        expected_schema=8,
        expected_source_count=1,
    )
    assert out == dest
    assert len(replace_calls) == 1
    assert replace_calls[0][1] == dest
    assert replace_calls[0][2] == durable.GUI_RETRIES
    assert replace_calls[0][3] == durable.GUI_MAX_WAIT
    assert attempts == 2
    assert json.loads(dest.read_text(encoding="utf-8"))["schema"] == 8
    assert [p for p in tmp_path.iterdir() if p.suffix == ".tmp"] == []


# ==============================================================================
# 3. page_cinema Cold-Boot Lazy Imports + WEEKDAY_LABELS + monkeypatch.setattr
# ==============================================================================


def test_page_cinema_ast_has_zero_eager_heavy_imports() -> None:
    src = (REPO_ROOT / "cozone" / "gui" / "studio" / "page_cinema.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    forbidden_modules = {
        "requests",
        "requests.adapters",
        "cinema_providers",
        "cinema_subtitles",
        "cinema_curated",
        "cinema_sources_dialog",
        "cinema_player",
        "cinema_player_window",
    }
    eager_hits: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in forbidden_modules or alias.name.split(".")[0] == "requests":
                    eager_hits.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            mod = (node.module or "").split(".")[-1]
            if (node.module or "") in forbidden_modules or mod in forbidden_modules:
                eager_hits.append(node.module or mod)
    assert eager_hits == [], f"Found eager top-level imports in page_cinema.py: {eager_hits}"
    assert page_cinema.WEEKDAY_LABELS == cinema_curated.WEEKDAY_LABELS
    assert len(page_cinema.WEEKDAY_LABELS) == 7


def test_page_cinema_fresh_import_defers_heavy_modules_until_accessed() -> None:
    code = (
        "import json, sys\n"
        "import cozone.gui.studio.page_cinema as pc\n"
        "deferred = [\n"
        "    'cozone.core.cinema_providers',\n"
        "    'cozone.core.cinema_subtitles',\n"
        "    'cozone.gui.studio.cinema_sources_dialog',\n"
        "]\n"
        "loaded_on_import = [m for m in deferred if m in sys.modules]\n"
        "wd_ok = len(pc.WEEKDAY_LABELS) == 7 and pc.WEEKDAY_LABELS[0] == (1, '周一')\n"
        "fn = pc.verify_stream_url\n"
        "loaded_after_attr = 'cozone.core.cinema_providers' in sys.modules and callable(fn)\n"
        "print(json.dumps({'loaded_on_import': loaded_on_import, 'wd_ok': wd_ok, 'loaded_after_attr': loaded_after_attr}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload["loaded_on_import"] == []
    assert payload["wd_ok"] is True
    assert payload["loaded_after_attr"] is True


def test_page_cinema_lazy_exports_honor_monkeypatch_setattr_and_undo(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(page_cinema, "app_dir", lambda: tmp_path)

    sentinel_routes = (
        PlayRoute(
            name="快线",
            episodes=(PlayEpisode("第01集", "https://cdn.example.org/ep1.m3u8"),),
            source_id="vod_fast",
            source_name="快线",
            latency_ms=88,
        ),
    )

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(page_cinema, "match_playable_routes", lambda *_a, **_kw: sentinel_routes)
        mp.setattr(page_cinema, "get_source_latency_ms", lambda sid: 42 if sid == "vod_fast" else 500)
        mp.setattr(page_cinema, "verify_stream_url", lambda *_a, **_kw: True)
        mp.setattr(page_cinema, "get_curated_vertical_items", lambda *_a, **_kw: [])

        got = page_cinema._call_match_playable_routes([], "测试")
        assert got == sentinel_routes
        assert page_cinema.CinemaHubPage._pick_lowest_ewma_route_index(
            (
                PlayRoute(
                    name="慢",
                    episodes=(PlayEpisode("1", "https://cdn.example.org/slow.m3u8"),),
                    source_id="vod_slow",
                    source_name="慢",
                    latency_ms=100,
                ),
                sentinel_routes[0],
            )
        ) == 1
        assert page_cinema.verify_stream_url("http://127.0.0.1/ignored_by_monkeypatch.m3u8") is True

        host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "dl")))
        hub = page_cinema.CinemaHubPage(host)
        try:
            hub._init_load_timer.stop()
            hub._load_curated_vertical("curated")
            assert hub.grid_model.all_items() == []
        finally:
            hub.shutdown()
            hub.deleteLater()
            _flush_qt(qapp)

    # After context exit, real verify_stream_url is restored and rejects loopback SSRF again
    assert page_cinema.verify_stream_url("http://127.0.0.1/blocked.m3u8") is False


# ==============================================================================
# 4. CinemaHubPage.shutdown() Worker Teardown & Completion Callback Guards
# ==============================================================================


def test_cinema_hub_shutdown_cancels_disconnects_and_releases_active_and_auto_sub_workers(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(page_cinema, "app_dir", lambda: tmp_path)
    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "dl")))
    hub = page_cinema.CinemaHubPage(host)
    hub._init_load_timer.stop()

    block_ev = threading.Event()
    received_callbacks: list[str] = []

    w_active = qthreads.FnWorker(lambda _stop: (block_ev.wait(2.0), "active")[1], abandon=True)
    w_sub = qthreads.FnWorker(lambda _stop: (block_ev.wait(2.0), "sub")[1], abandon=True)
    w_active.done.connect(lambda *_a: received_callbacks.append("active"))
    w_sub.done.connect(lambda *_a: received_callbacks.append("sub"))

    hub._active_workers.extend([w_active, w_sub])
    hub._auto_sub_worker = w_sub
    w_active.start()
    w_sub.start()

    try:
        hub.shutdown()
        _flush_qt(qapp)

        assert hub._shut is True
        assert hub._auto_sub_worker is None
        assert hub._active_workers == []
        assert w_active.cancelled is True
        assert w_sub.cancelled is True
        assert received_callbacks == []
    finally:
        block_ev.set()
        qthreads.wait_orphans(2000)
        hub.deleteLater()
        _flush_qt(qapp)


def test_cinema_hub_active_worker_callbacks_noop_cleanly_after_shutdown(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(page_cinema, "app_dir", lambda: tmp_path)
    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "dl")))
    hub = page_cinema.CinemaHubPage(host)
    hub._init_load_timer.stop()

    item = CinemaItem(key="wl_1", title="追剧测试", source_id="vod_1", source_name="测试源")
    hub._store.toggle_watchlist(item)

    badge_emits: list[int] = []
    hub.watchlist_badge_changed.connect(badge_emits.append)

    gate = threading.Event()
    monkeypatch.setattr(
        page_cinema,
        "match_playable_routes",
        lambda *_a, **_kw: (
            gate.wait(1.0),
            (
                PlayRoute(
                    name="R1",
                    episodes=(
                        PlayEpisode("1", "https://cdn.example.org/1.m3u8"),
                        PlayEpisode("2", "https://cdn.example.org/2.m3u8"),
                    ),
                    source_id="vod_1",
                    source_name="R1",
                ),
            ),
        )[1],
    )

    hub.check_watchlist_updates_background(allow_in_tests=True)
    assert len(hub._active_workers) == 1
    hub.shutdown()
    gate.set()
    qthreads.wait_orphans(2000)
    _flush_qt(qapp)

    assert badge_emits == []
    assert hub._active_workers == []
    hub.deleteLater()
    _flush_qt(qapp)


# ==============================================================================
# 5. CinemaSourcesPanel Remote Subscription FnWorker(abandon=True)
# ==============================================================================


def test_cinema_sources_remote_subscription_worker_uses_abandon_true(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cinema_sources_dialog, "app_dir", lambda: tmp_path)
    block_ev = threading.Event()

    def _slow_fetch(url: str, *, proxy=None, timeout: float = 10.0):
        block_ev.wait(2.0)
        return ([], [])

    monkeypatch.setattr(cinema_sources_dialog, "fetch_remote_vod_subscription", _slow_fetch)

    panel = cinema_sources_dialog.CinemaSourcesPanel(None)
    try:
        panel.sub_url_edit.setText("https://clean-sub.example.org/cinema-pack.json")
        panel._sync_remote_subscription()
        assert len(panel._probe_workers) == 1
        wk = panel._probe_workers[0]
        assert wk._abandon is True

        t0 = time.perf_counter()
        panel.shutdown()
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert wk.cancelled is True
        assert panel._probe_workers == []
        assert elapsed_ms < 500.0
    finally:
        block_ev.set()
        qthreads.wait_orphans(2000)
        panel.deleteLater()
        _flush_qt(qapp)


# ==============================================================================
# 6. _CinemaHeroBanner.apply_theme() _applied_theme_sig Short-Circuit Dedup
# ==============================================================================


def test_hero_banner_apply_theme_deduplicates_identical_theme_signature(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    orig_name = studio_theme.name
    orig_accent = studio_theme.accent_key
    palette_calls: list[tuple[str, str]] = []
    real_resolve = cinema_poster_wall.resolve_poster_wall_palette

    def _spy_resolve(theme_name: str | None = None):
        palette_calls.append((str(studio_theme.name), str(studio_theme.accent_key)))
        return real_resolve(theme_name)

    monkeypatch.setattr(cinema_poster_wall, "resolve_poster_wall_palette", _spy_resolve)
    cache = cinema_poster_wall._PosterCache(disk_dir=tmp_path / "posters")
    banner = cinema_poster_wall._CinemaHeroBanner(cache, lambda _u: None, lambda: set())
    try:
        assert len(palette_calls) == 1
        initial_sig = banner._applied_theme_sig
        assert initial_sig == (str(studio_theme.name), str(studio_theme.accent_key))

        # Repeated calls with unchanged (theme, accent) must short-circuit with 0 palette rebuilds
        banner.apply_theme()
        banner._apply_styles()
        assert len(palette_calls) == 1

        # Changing theme name triggers exactly 1 rebuild and updates _applied_theme_sig
        next_theme = "alabaster" if orig_name != "alabaster" else "obsidian"
        monkeypatch.setattr(studio_theme, "_resolved", next_theme)
        banner.apply_theme()
        assert len(palette_calls) == 2
        assert banner._applied_theme_sig == (next_theme, str(studio_theme.accent_key))

        # Calling again on the new theme short-circuits
        banner.apply_theme()
        assert len(palette_calls) == 2

        # Changing accent key triggers rebuild
        next_accent = "emerald" if orig_accent != "emerald" else "cobalt"
        monkeypatch.setattr(studio_theme, "_accent", next_accent)
        banner.apply_theme()
        assert len(palette_calls) == 3
        assert banner._applied_theme_sig == (next_theme, next_accent)
    finally:
        banner.shutdown()
        banner.deleteLater()
        _flush_qt(qapp)
