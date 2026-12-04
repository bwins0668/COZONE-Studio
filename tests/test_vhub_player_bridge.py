"""Offline zero-network unit tests for VhubPlayerBridge and refactored vhub_browser."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json
import sys
import time
from typing import Any

import pytest
from PySide6.QtCore import QCoreApplication, QDateTime, QEvent, QObject, Signal
from PySide6.QtWidgets import QApplication

from cozone.core.cinema_subtitles import SubtitleCue, SubtitleTrack
from cozone.core.vhub_models import (
    VhubStreamCandidate,
    VhubStreamResult,
    VhubSubtitleTrack,
    VhubVideoItem,
)
from cozone.gui.studio import vhub_browser as vb
from cozone.gui.studio.javdb_player_host import JavdbPlayerHost
from cozone.gui.studio.javdb_player_window import movie_number
from cozone.gui.studio.vhub_player_bridge import VhubPlayerBridge


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush_qt(qapp: QApplication) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    qapp.processEvents()


def _make_item(
    idx: int = 1,
    *,
    site_key: str = "missav",
    code: str = "",
    title: str = "",
    badge: str = "中文字幕",
) -> VhubVideoItem:
    return VhubVideoItem(
        site_key=site_key,
        video_id=f"vid-{idx}",
        title=title or (f"{code} 测试标题 {idx}" if code else f"普通中文标题影片 {idx}"),
        url=f"https://missav.ws/video-{idx}",
        cover_url=f"https://d.surrit.com/video-{idx}/cover-t.jpg",
        duration="01:23:45",
        badge=badge,
        code=code,
    )


def _make_stream(
    *,
    url: str = "https://c.surrit.com/abc-123/playlist.m3u8",
    candidates: tuple[VhubStreamCandidate, ...] = (),
    headers: dict[str, str] | None = None,
    subtitles: tuple[VhubSubtitleTrack, ...] = (),
    is_hls: bool = True,
) -> VhubStreamResult:
    hdrs = (
        dict(headers)
        if headers is not None
        else {
            "User-Agent": "CustomDesktopUA/134.0",
            "Referer": "https://missav.ws/video-1",
            "Origin": "https://missav.ws",
        }
    )
    return VhubStreamResult(
        url=url,
        headers=hdrs,
        is_hls=is_hls,
        subtitles=subtitles,
        candidates=candidates,
    )


# ------------------------------------------------------------------ import & Lite checks


def test_top_level_imports_never_load_webengine() -> None:
    assert "PySide6.QtWebEngineWidgets" not in sys.modules
    assert "PySide6.QtWebEngineCore" not in sys.modules
    assert vb.install_m3u8_sniffer is vb.install_vhub_request_guard


def test_lite_mode_disables_webengine_helpers(monkeypatch) -> None:
    monkeypatch.setattr(vb, "_is_frozen_lite", lambda: True)
    assert vb.webengine_available() is False
    assert vb.make_vhub_profile() is None
    assert vb.install_vhub_request_guard(object()) is None

    monkeypatch.setattr(vb, "_is_frozen_lite", lambda: False)
    monkeypatch.setitem(sys.modules, "PySide6.QtWebEngineCore", None)
    assert vb.webengine_available() is False
    assert vb.make_vhub_profile() is None


# ------------------------------------------------------------------ ad & policy URL filter


@pytest.mark.parametrize(
    "ad_url",
    [
        "https://www.googletagmanager.com/gtm.js?id=GTM-123",
        "https://www.google-analytics.com/analytics.js",
        "https://pubads.g.doubleclick.net/gampad/ads",
        "https://syndication.exoclick.com/splash.php",
        "https://poweredby.jads.co.juicyads.com/ad.js",
        "https://ads.trafficjunky.net/ads?zone_id=1",
        "https://a.tsyndicate.com/sdk/v1/p.js",
        "https://c1.popads.net/pop.js",
        "https://cdn.popcash.net/pop.js",
        "https://cdn.adsterra.net/banner.js",
        "https://go.myavlive.com/cam/123",
        "https://creative.stripchat.global/live",
        "https://cbjpeg.chaturbate.com/stream",
        "https://a.realsrv.com/ad-provider.js",
        "https://a.magsrv.com/ad-provider.js",
        "https://gajukogyxywahu.com/popup.js",
        "https://go.clickadu.net/r",
        "https://cdn.propellerads.net/tag.js",
        "https://s.hilltopads.net/ad.js",
    ],
)
def test_is_blocked_ad_url_blocks_known_ad_and_popup_domains(ad_url: str) -> None:
    assert vb.is_blocked_ad_url(ad_url) is True
    assert vb.should_block_vhub_request(ad_url) is True
    assert vb.is_observable_media_url(ad_url + "/promo.mp4") is False


@pytest.mark.parametrize(
    "clean_url",
    [
        "https://missav.ws/dm278/chinese-subtitle",
        "https://c.surrit.com/96dd8eee-8b1e-4e36-9b71-d976e21c7eda/playlist.m3u8",
        "https://d.surrit.com/hmn-916/cover-t.jpg",
        "https://challenges.cloudflare.com/cdn-cgi/challenge-platform/h/b/turnstile",
        "https://jable.tv/videos/abc-123/",
        "",
        "not-a-url",
    ],
)
def test_is_blocked_ad_url_allows_legitimate_and_cloudflare_urls(clean_url: str) -> None:
    assert vb.is_blocked_ad_url(clean_url) is False


@pytest.mark.parametrize(
    "forbidden_url",
    [
        "https://instagram.com/reel/abc",
        "https://www.instagram.com/p/123/",
        "https://instagr.am/test",
        "https://scontent.cdninstagram.com/v/img.jpg",
        "http://examplehiddenservice.onion/video",
        "https://lclf.example.org/home",
        "https://www.cg51.me/index.html",
        "https://cgw.example.net/list",
        "https://hjsq.example.com/a",
        "https://qysq.example.com/b",
        "https://51cg1.com/archives/1",
        "https://haijiao.com/post/1",
    ],
)
def test_forbidden_domains_are_blocked(forbidden_url: str) -> None:
    assert vb.is_forbidden_vhub_url(forbidden_url) is True
    assert vb.should_block_vhub_request(forbidden_url) is True


def test_is_observable_media_url_filters_genuinely() -> None:
    assert vb.is_observable_media_url("https://c.surrit.com/uuid/playlist.m3u8") is True
    assert vb.is_observable_media_url("https://cdn.example.org/v/720p.mp4?token=1") is True
    assert vb.is_observable_media_url("https://cdn.example.org/stream?fmt=video.m3u8") is True
    assert vb.is_observable_media_url("https://c.surrit.com/uuid/seg001.ts") is False
    assert vb.is_observable_media_url("https://d.surrit.com/slug/cover-t.jpg") is False
    assert vb.is_observable_media_url("https://cdn.exoclick.com/ad.mp4") is False
    assert vb.is_observable_media_url("https://instagram.com/v/clip.mp4") is False
    assert vb.is_observable_media_url("file:///C:/video.mp4") is False


# ------------------------------------------------------------------ challenge / age-gate helpers


def test_interstitial_and_age_gate_detection() -> None:
    assert vb.is_challenge_interstitial("请稍候...", "") is True
    assert vb.is_challenge_interstitial("請稍候…", "") is True
    assert vb.is_challenge_interstitial("Just a moment...", "") is True
    assert vb.is_challenge_interstitial("Site", "Please verify you are human to continue") is True
    assert vb.is_challenge_interstitial("", "") is True
    assert vb.is_challenge_interstitial("中文字幕 - 视频目录", "影片列表内容" * 30) is False

    assert vb.is_age_gate_page("Age Check", "Are you 18 or older? Please confirm.") is True
    assert vb.is_age_gate_page("提示", "请确认您已年满18岁") is True
    assert vb.is_age_gate_page("目录", ("视频条目 " * 400) + " 18+") is False


# ------------------------------------------------------------------ VhubCookieJar


class _FakeCookieStore(QObject):
    cookieAdded = Signal(object)
    cookieRemoved = Signal(object)

    def __init__(self) -> None:
        super().__init__()
        self.load_all_calls = 0

    def loadAllCookies(self) -> None:  # noqa: N802
        self.load_all_calls += 1


@dataclass
class _FakeCookie:
    _domain: str
    _name: bytes
    _value: bytes
    _path: str = "/"
    _secure: bool = False
    _expired: bool = False

    def domain(self) -> str:
        return self._domain

    def name(self) -> bytes:
        return self._name

    def value(self) -> bytes:
        return self._value

    def path(self) -> str:
        return self._path

    def isSecure(self) -> bool:  # noqa: N802
        return self._secure

    def isSessionCookie(self) -> bool:  # noqa: N802
        return not self._expired

    def expirationDate(self) -> QDateTime:  # noqa: N802
        if self._expired:
            return QDateTime.currentDateTimeUtc().addSecs(-60)
        return QDateTime()


class _FakeProfile:
    def __init__(self, store: _FakeCookieStore) -> None:
        self._store = store

    def cookieStore(self) -> _FakeCookieStore:  # noqa: N802
        return self._store


def test_cookie_jar_domain_path_secure_and_store_sync(qapp) -> None:
    store = _FakeCookieStore()
    jar = vb.VhubCookieJar(_FakeProfile(store))
    assert store.load_all_calls == 1

    # Add cookies via profile store signals
    store.cookieAdded.emit(_FakeCookie(".missav.ws", b"cf_clearance", b"tok123", "/", True))
    store.cookieAdded.emit(_FakeCookie("sub.missav.ws", b"theme", b"dark", "/dm278", False))
    store.cookieAdded.emit(_FakeCookie(".missav.ws", b"expired_c", b"old", "/", False, True))

    assert jar.cookies_for_url("https://missav.ws/new") == {"cf_clearance": "tok123"}
    assert jar.cookies_for_url("http://missav.ws/new") == {}  # secure cookie skipped over http
    assert jar.cookies_for_url("https://sub.missav.ws/dm278/page") == {
        "cf_clearance": "tok123",
        "theme": "dark",
    }
    assert jar.cookies_for_url("https://sub.missav.ws/other") == {"cf_clearance": "tok123"}
    assert jar.cookies_for_url("https://evilmissav.ws/new") == {}  # no suffix confusion

    # Override via set_cookie + remove via signal
    jar.set_cookie("sub.missav.ws", "cf_clearance", "specific_tok", path="/dm278", secure=True)
    assert jar.cookies_for_url("https://sub.missav.ws/dm278/list")["cf_clearance"] == "specific_tok"

    store.cookieRemoved.emit(_FakeCookie(".missav.ws", b"cf_clearance", b"", "/"))
    assert jar.cookies_for_url("https://missav.ws/new") == {}

    # Thread safety under concurrent writes & reads
    def _worker(i: int) -> dict[str, str]:
        jar.set_cookie("jable.tv", f"k{i % 5}", f"v{i}")
        return jar.cookies_for_url("https://jable.tv/latest-updates/")

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_worker, range(40)))
    assert all(isinstance(r, dict) and r for r in results)

    jar.shutdown()
    # After shutdown, store signals no longer mutate jar
    store.cookieAdded.emit(_FakeCookie(".jable.tv", b"after_shut", b"x"))
    assert "after_shut" not in jar.cookies_for_url("https://jable.tv/")


# ------------------------------------------------------------------ VhubGateDialog


def test_gate_dialog_lite_fallback_and_external_open(qapp, monkeypatch) -> None:
    monkeypatch.setattr(vb, "webengine_available", lambda: False)
    opened: list[str] = []
    monkeypatch.setattr(vb.QDesktopServices, "openUrl", lambda qurl: opened.append(qurl.toString()) or True)

    dlg = vb.VhubGateDialog(url="https://missav.ws/new", kind="cloudflare", site_title="MissAV")
    try:
        assert dlg.windowTitle() == "站点验证 · MissAV"
        assert dlg._lite_placeholder is not None
        assert dlg.done_btn.isEnabled() is False
        assert dlg.reload_btn.isEnabled() is False
        assert dlg._poll_timer.isActive() is False

        # Forbidden URL is refused
        assert dlg.load("https://www.instagram.com/reel/123") is False
        assert dlg.load("https://cg51.example.com/") is False
        assert dlg.url == "https://missav.ws/new"

        dlg.open_external()
        assert opened == ["https://missav.ws/new"]
    finally:
        dlg.shutdown()
        dlg.deleteLater()
        _flush_qt(qapp)


def test_gate_dialog_auto_clear_manual_confirm_and_cancel(qapp, monkeypatch) -> None:
    monkeypatch.setattr(vb, "webengine_available", lambda: False)

    # 1. Auto-clear state machine via _handle_probe_result
    dlg = vb.VhubGateDialog(url="https://missav.ws/new", kind="cloudflare")
    verified_urls: list[str] = []
    cancelled_events: list[bool] = []
    dlg.verified.connect(verified_urls.append)
    dlg.cancelled.connect(lambda: cancelled_events.append(True))

    try:
        # Interstitial stays open
        assert dlg._handle_probe_result(
            {"title": "请稍候...", "text": "Verify you are human", "readyState": "complete", "hasTurnstile": True, "linkCount": 2}
        ) is False
        assert dlg._handle_probe_result("") is False
        assert dlg._handle_probe_result("{not-json") is False
        assert verified_urls == []

        # First clean poll (JSON string matching PySide6 runJavaScript marshaling) arms counter
        clean_payload = {
            "title": "中文字幕 - MissAV",
            "text": "视频条目标题详情 " * 20,
            "url": "https://missav.ws/dm278/chinese-subtitle",
            "readyState": "complete",
            "hasTurnstile": False,
            "linkCount": 24,
        }
        assert "JSON.stringify(" in vb._GATE_PROBE_JS
        assert dlg._handle_probe_result(json.dumps(clean_payload, ensure_ascii=False)) is False
        assert verified_urls == []

        # Second consecutive clean poll clears and emits verified ONCE
        assert dlg._handle_probe_result(json.dumps(clean_payload, ensure_ascii=False)) is True
        assert verified_urls == ["https://missav.ws/dm278/chinese-subtitle"]
        assert dlg._poll_timer.isActive() is False

        # Closing afterwards never fires cancelled
        dlg.close()
        assert cancelled_events == []
    finally:
        dlg.shutdown()
        dlg.shutdown()  # idempotent
        dlg.deleteLater()
        _flush_qt(qapp)

    # 2. Cancel path emits cancelled once and stops timer
    dlg2 = vb.VhubGateDialog(url="https://jable.tv/", kind="age_gate")
    cancelled2: list[bool] = []
    dlg2.cancelled.connect(lambda: cancelled2.append(True))
    try:
        # Age gate compact text keeps gate open
        assert dlg2._handle_probe_result(
            {"title": "确认", "text": "请确认您已年满18岁进入本站", "readyState": "complete", "hasTurnstile": False, "linkCount": 2}
        ) is False
        dlg2._poll_timer.start()
        dlg2.reject()
        dlg2.close()
        assert dlg2._poll_timer.isActive() is False
        assert len(cancelled2) == 1
    finally:
        dlg2.shutdown()
        dlg2.deleteLater()
        _flush_qt(qapp)


# ------------------------------------------------------------------ VhubPlayerBridge


def test_player_bridge_play_headers_queue_and_lifecycle(qapp, monkeypatch) -> None:
    recorded_plays: list[dict[str, Any]] = []
    stop_calls: list[bool] = []

    def fake_play_candidate(self, item, candidate=None, episode=None, *, route=None, headers=None, is_preview=False, resume_ms=0):
        recorded_plays.append(
            {
                "item": item,
                "candidate": candidate,
                "headers": dict(headers or {}),
                "is_preview": is_preview,
                "resume_ms": resume_ms,
            }
        )
        return True

    def fake_stop_playback(self):
        stop_calls.append(True)

    monkeypatch.setattr(JavdbPlayerHost, "play_candidate", fake_play_candidate)
    monkeypatch.setattr(JavdbPlayerHost, "stop_playback", fake_stop_playback)

    class _FakeSettings:
        def proxy_for(self, scope: str) -> str:
            return "http://127.0.0.1:7890" if scope == "sites" else ""

    class _FakeHost:
        s = _FakeSettings()

    bridge = VhubPlayerBridge(_FakeHost())
    assert bridge.player_window is None
    assert bridge.current_item is None
    assert bridge._resolve_proxy() == "http://127.0.0.1:7890"

    started_items: list[Any] = []
    resolved_items: list[Any] = []
    closed_count: list[bool] = []
    bridge.playback_started.connect(started_items.append)
    bridge.resolve_item_requested.connect(resolved_items.append)
    bridge.player_closed.connect(lambda: closed_count.append(True))

    item0 = _make_item(0, code="HMN-915")
    item1 = _make_item(1, code="HMN-916")
    item2 = _make_item(2, code="", title="这是一部没有番号但有很长中文标题的影片用于测试截取与队列映射效果")
    item3 = _make_item(3, code="", title="这是一部没有番号但有很长中文标题的影片用于测试截取与队列映射效果_第二集")
    queue = [item0, item1, item2, item3]

    stream1 = _make_stream(
        url="https://c.surrit.com/96dd8eee/playlist.m3u8",
        candidates=(
            VhubStreamCandidate(url="https://c.surrit.com/96dd8eee/playlist.m3u8", label="自动", quality="AUTO", is_hls=True),
            VhubStreamCandidate(url="https://c.surrit.com/96dd8eee/720p/video.m3u8", label="720P", quality="720P", is_hls=True),
        ),
    )

    try:
        ok = bridge.play_stream(item1, stream1, queue=queue)
        assert ok is True
        win = bridge.player_window
        assert win is not None
        assert win.parent() is None  # standalone parentless window
        assert bridge.current_item is item1
        assert started_items == [item1]
        assert win.windowTitle() == "HMN-916"
        assert len(recorded_plays) == 1

        # Verify headers & candidates forwarding
        call = recorded_plays[0]
        assert call["is_preview"] is False
        assert call["headers"]["User-Agent"] == "CustomDesktopUA/134.0"
        assert call["headers"]["Referer"] == "https://missav.ws/video-1"
        assert call["headers"]["Origin"] == "https://missav.ws"
        assert call["candidate"].url == "https://c.surrit.com/96dd8eee/playlist.m3u8"
        assert win.line_combo.count() == 2
        assert win.quality_combo.count() == 2

        # Queue position and Next/Prev -> resolve_item_requested mapping
        assert win._queue_pos == 1
        assert len(win._queue) == 4
        assert win.has_queue_next() is True

        assert win._step_queue(1) is True
        assert resolved_items[-1] is item2
        assert win._step_queue(-1) is True
        assert resolved_items[-1] is item0

        # Long duplicate-prefix non-code items have distinct vod_ids and resolve accurately
        win.play_queue_row(2)
        win.play_queue_row(3)
        assert resolved_items[-2] is item2
        assert resolved_items[-1] is item3
        assert movie_number(win._queue[2]) == win._queue[2].vod_id
        assert win._queue[2].vod_id != win._queue[3].vod_id

        # Second play_stream reuses the exact same standalone window (no queue wipe when queue=())
        stream2 = _make_stream(url="https://cdn.example.org/movie2.mp4", is_hls=False, candidates=())
        assert bridge.play_stream(item2, stream2) is True
        assert bridge.player_window is win
        assert bridge.current_item is item2
        assert len(win._queue) == 4
        assert win._queue_pos == 2
        assert recorded_plays[-1]["candidate"].url == "https://cdn.example.org/movie2.mp4"
        assert recorded_plays[-1]["candidate"].mime == "video/mp4"

        # stop() stops playback without destroying window
        bridge.stop()
        assert bridge.player_window is win
        assert bridge.current_item is None
        assert len(stop_calls) >= 1

        # User closing window emits player_closed
        win.close()
        _flush_qt(qapp)
        assert len(closed_count) == 1
        assert bridge.current_item is None

        # Empty stream rejected cleanly
        bad_stream = VhubStreamResult(url="", headers={}, candidates=())
        assert bridge.play_stream(item0, bad_stream) is False
    finally:
        bridge.shutdown()
        bridge.shutdown()  # idempotent
        assert bridge.player_window is None
        assert bridge.play_stream(item0, stream1) is False
        _flush_qt(qapp)


def test_player_bridge_subtitle_wiring_and_proxy_fallback(qapp, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(JavdbPlayerHost, "play_candidate", lambda *a, **kw: True)
    monkeypatch.setattr(JavdbPlayerHost, "stop_playback", lambda *a, **kw: None)

    def _broken_proxy() -> str | None:
        raise RuntimeError("proxy boom")

    bridge = VhubPlayerBridge(None, proxy_getter=_broken_proxy)
    assert bridge._resolve_proxy() is None

    # 1. Local .vtt subtitle track
    vtt_file = tmp_path / "sample.vtt"
    vtt_file.write_text("WEBVTT\n\n00:00:01.000 --> 00:00:04.000\n你好世界\n", encoding="utf-8")

    item = _make_item(10, code="SUB-001")
    local_stream = _make_stream(
        subtitles=(VhubSubtitleTrack(lang="zh", label="中文", url=str(vtt_file)),),
    )

    try:
        assert bridge.play_stream(item, local_stream) is True
        win = bridge.player_window
        assert win is not None
        assert win.player._sub_track is not None
        assert win.player._sub_track.cue_at(2000) == "你好世界"

        # 2. Remote https subtitle track via injected offline fetcher (zero network)
        remote_track = SubtitleTrack(
            [SubtitleCue(start_ms=500, end_ms=3000, text="远端字幕")],
            source_name="remote.vtt",
        )
        fetched_urls: list[str] = []

        def _fake_sub_fetch(url: str, *, source_name: str = "", proxy: str | None = None) -> SubtitleTrack:
            fetched_urls.append(url)
            return remote_track

        bridge._subtitle_fetcher = _fake_sub_fetch
        remote_stream = _make_stream(
            subtitles=(VhubSubtitleTrack(lang="zh", label="中字", url="https://cdn.example.org/sub.vtt"),),
        )
        assert bridge.play_stream(item, remote_stream) is True

        deadline = time.monotonic() + 3.0
        while win.player._sub_track is not remote_track and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.02)

        assert fetched_urls == ["https://cdn.example.org/sub.vtt"]
        assert win.player._sub_track is remote_track
        assert win.player._sub_track.cue_at(1500) == "远端字幕"
    finally:
        bridge.shutdown()
        _flush_qt(qapp)


def test_webengine_never_imported_throughout_suite() -> None:
    assert "PySide6.QtWebEngineWidgets" not in sys.modules
    assert "PySide6.QtWebEngineCore" not in sys.modules
