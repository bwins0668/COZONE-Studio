"""COZONE v1.1.0 S23 offline gate tests:
- Official API multi-mirror discovery from /api/v1/startup, strict HTTPS + domain whitelist SSRF defense,
  RAM-only EWMA latency/cooldown health ranking, timeout/5xx failover (primary jdforrepam.com preserved),
  two-stage manual captcha contract preservation, and RAM-only catalog cache prewarming.
- DbDetailPage "聚合源搜正片" clean movie-code extraction and signal passthrough
  (DbDetailPage.request_cross_portal_search -> JavdbSectionPage.cross_section_search_requested).
- DbDetailPage animated ShimmerSkeleton (load_ui=True / load_ui=False, 0% idle CPU when hidden),
  zero hardcoded hex literals across S23 modules, JavdbPlayerWindow multi-monitor High-DPI screen clamping,
  4-theme WCAG AA (>= 4.5:1) pixel contrast, zero FORBIDDEN_DISCLOSURE_RE hits, and offscreen screenshots.
"""
from __future__ import annotations

import base64
import inspect
import json
import os
from pathlib import Path
import re
import socket
import time
from types import SimpleNamespace
from typing import Any

import pytest
import requests

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import (
    QBuffer,
    QByteArray,
    QCoreApplication,
    QEvent,
    QIODevice,
    QPoint,
    QRect,
    QSize,
    Qt,
)
from PySide6.QtGui import QColor, QFont, QImage, QPainter
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QFrame,
    QLabel,
    QLineEdit,
    QPushButton,
    QWidget,
)

from cozone.core import db_credentials, settings
from cozone.core.cinema_models import CinemaItem
from cozone.core.javdb_api import (
    API_BASE_URL,
    JavdbApiClient,
    JavdbApiError,
)
from cozone.core.javdb_models import (
    PRIMARY_API_HOST,
    JavdbCatalogResult,
    JavdbPageState,
    JavdbStreamCandidate,
    allowed_api_hosts,
    clear_official_api_hosts,
    clear_official_mirror_hosts,
    extract_official_api_hosts_from_startup,
    get_api_host_health,
    is_official_api_host,
    ordered_api_hosts,
    record_api_host_outcome,
    register_official_api_hosts,
)
from cozone.gui.studio import db_detail_page as detail_mod
from cozone.gui.studio import db_detail_sections as sections_mod
from cozone.gui.studio import javdb_player_window as player_mod
from cozone.gui.studio import javdb_web_bridge as bridge_mod
from cozone.gui.studio import javdb_workspace as ws_mod
from cozone.gui.studio.db_detail_page import DbDetailPage
from cozone.gui.studio.db_detail_sections import extract_clean_movie_code
from cozone.gui.studio.javdb_player_window import JavdbPlayerWindow, MIN_SIZE, clamp_window_rect_to_screens
from cozone.gui.studio.motion import ShimmerSkeleton, set_force_motion_for_tests
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme

REPO_ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN_DISCLOSURE_RE = re.compile(r"javdb|五击|五次|连点|隐藏入口|隐藏工作区", re.IGNORECASE)
HARDCODED_HEX_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")
_MINIMAL_GIF89A: bytes = base64.b64decode(
    "R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7"
)

S23_MODULES: tuple[str, ...] = (
    "cozone/core/javdb_api.py",
    "cozone/core/javdb_models.py",
    "cozone/gui/studio/javdb_workspace.py",
    "cozone/gui/studio/javdb_cinema_stage.py",
    "cozone/gui/studio/javdb_player_window.py",
    "cozone/gui/studio/db_detail_page.py",
    "cozone/gui/studio/db_detail_sections.py",
)


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    inst = QApplication.instance() or QApplication([])
    studio_theme.apply("obsidian", app=inst)
    return inst


@pytest.fixture(autouse=True)
def _offline_sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import urllib.request

    app_root = tmp_path / "app"
    app_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "app_dir", lambda: app_root)
    monkeypatch.setattr(db_credentials, "default_credentials_path", lambda: app_root / "db-module" / "c.bin")

    def _forbid_network(*args: Any, **_kwargs: Any):
        raise AssertionError(f"Offline S23 test attempted real network call: {args!r}")

    monkeypatch.setattr(requests.Session, "request", _forbid_network)
    monkeypatch.setattr(urllib.request, "urlopen", _forbid_network)
    monkeypatch.setattr(socket, "create_connection", _forbid_network)

    prev_theme = studio_theme.name
    prev_reduced = studio_theme.reduced_motion
    clear_official_mirror_hosts()
    clear_official_api_hosts()
    set_force_motion_for_tests(False)
    try:
        yield app_root
    finally:
        set_force_motion_for_tests(False)
        clear_official_mirror_hosts()
        clear_official_api_hosts()
        studio_theme.apply(prev_theme, reduced_motion=prev_reduced)


def _flush_qt(qapp: QApplication) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    qapp.processEvents()


def _wait_until(qapp: QApplication, predicate, timeout_s: float = 6.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    qapp.processEvents()
    return bool(predicate())


def _rel_luminance(color: QColor) -> float:
    def _ch(v: int) -> float:
        s = v / 255.0
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    return 0.2126 * _ch(color.red()) + 0.7152 * _ch(color.green()) + 0.0722 * _ch(color.blue())


def _contrast_ratio(a: QColor, b: QColor) -> float:
    l1, l2 = _rel_luminance(a), _rel_luminance(b)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def _sample_widget_contrast(root: QWidget, widget: QWidget) -> tuple[QColor, QColor, float]:
    img = root.grab().toImage()
    pos = widget.mapTo(root, QPoint(0, 0))
    rect = QRect(pos.x(), pos.y(), widget.width(), widget.height()).intersected(img.rect())
    assert rect.width() > 2 and rect.height() > 2, f"widget {widget.objectName()!r} empty rect {rect}"
    counts: dict[int, int] = {}
    for yy in range(rect.top(), rect.bottom() + 1):
        for xx in range(rect.left(), rect.right() + 1):
            rgb = img.pixel(xx, yy) & 0x00FFFFFF
            counts[rgb] = counts.get(rgb, 0) + 1
    dom_rgb = max(counts.items(), key=lambda kv: kv[1])[0]
    bg = QColor((dom_rgb >> 16) & 0xFF, (dom_rgb >> 8) & 0xFF, dom_rgb & 0xFF)
    best_fg = bg
    best_ratio = 1.0
    for rgb in counts:
        cand = QColor((rgb >> 16) & 0xFF, (rgb >> 8) & 0xFF, rgb & 0xFF)
        ratio = _contrast_ratio(cand, bg)
        if ratio > best_ratio:
            best_ratio = ratio
            best_fg = cand
    return bg, best_fg, best_ratio


def _make_mock_poster_png(label: str) -> bytes:
    img = QImage(360, 220, QImage.Format_ARGB32)
    img.fill(QColor(24, 32, 48))
    p = QPainter(img)
    p.setPen(QColor(96, 165, 250))
    p.drawRect(8, 8, 344, 204)
    font = QFont()
    font.setPointSize(16)
    font.setBold(True)
    p.setFont(font)
    p.setPen(QColor(244, 244, 246))
    p.drawText(img.rect(), Qt.AlignCenter, label)
    p.end()
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.WriteOnly)
    img.save(buf, "PNG")
    buf.close()
    return bytes(ba)


def _save_s23_screen(widget: QWidget, filename: str, qapp: QApplication) -> None:
    out_dir = os.environ.get("S23_SCREENS_DIR", "").strip()
    if not out_dir:
        return
    target_dir = Path(out_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    qapp.processEvents()
    pix = widget.grab()
    assert not pix.isNull() and pix.width() > 0 and pix.height() > 0
    assert pix.save(str(target_dir / filename))


class _FakeHttpResponse:
    def __init__(self, status_code: int = 200, payload: dict[str, Any] | None = None) -> None:
        self.status_code = status_code
        self._content = json.dumps(payload or {}).encode("utf-8")

    @property
    def content(self) -> bytes:
        return self._content

    def close(self) -> None:
        pass


class _ScriptedSession:
    """Offline session replaying per-call responses or raising scripted exceptions."""

    def __init__(self, steps: list[Any]) -> None:
        self.steps = list(steps)
        self.calls: list[dict[str, Any]] = []
        self.trust_env = False

    def request(self, method: str, url: str, **kwargs: Any) -> _FakeHttpResponse:
        self.calls.append({"method": method, "url": url, **kwargs})
        if not self.steps:
            raise AssertionError(f"Unexpected extra HTTP call: {method} {url}")
        step = self.steps.pop(0)
        if callable(step):
            return step(method, url, kwargs)
        if isinstance(step, BaseException):
            raise step
        return step

    def close(self) -> None:
        pass


class _FakeCredStore:
    def load_credentials(self):
        return None

    def save_credentials(self, *_args, **_kwargs) -> bool:
        return True

    def forget(self) -> bool:
        return True


class _OfflineDetailStubClient:
    """Offline detail client with preview-only sample metadata (desensitized)."""

    def __init__(self, *, delay_s: float = 0.0) -> None:
        self.delay_s = delay_s
        self.token = ""
        self.closed = False

    def is_closed(self) -> bool:
        return self.closed

    def set_token(self, token: str) -> None:
        self.token = str(token or "")

    def clear_token(self) -> None:
        self.token = ""

    def set_device_uuid(self, _uuid: str) -> None:
        pass

    def close(self) -> None:
        self.closed = True

    def latest_movies(self, **_kwargs):
        return {
            "current_page": 1,
            "movies": [
                {
                    "id": "demo01",
                    "number": "DEMO-101",
                    "title": "深空观测样本一号",
                    "duration": 118,
                    "release_date": "2026-08-01",
                    "score": 4.7,
                },
                {
                    "id": "demo02",
                    "number": "DEMO-102",
                    "title": "极地航线样本二号",
                    "duration": 95,
                    "release_date": "2026-08-02",
                    "score": 4.5,
                },
            ],
        }

    def search(self, *_args, **_kwargs):
        return self.latest_movies()

    def rankings(self, **_kwargs):
        return self.latest_movies()

    def review_movies(self, *_args, **_kwargs):
        return {"movies": []}

    def movie_detail(self, movie_id: str, **_kwargs):
        if self.delay_s > 0:
            time.sleep(self.delay_s)
        return {
            "movie": {
                "id": str(movie_id),
                "number": "DEMO-101",
                "title": "深空观测样本一号",
                "cover_url": "https://cdn.example.invalid/cover/demo01.png",
                "release_date": "2026-08-01",
                "duration": 118,
                "score": 4.7,
                "director_name": "林远航",
                "maker_name": "星图影业",
                "publisher_name": "晨光发行",
                "series_name": "深空纪实",
                "actors": [{"name": "沈清风"}, {"name": "顾知夏"}],
                "tags": [{"name": "纪实"}, {"name": "高清"}, {"name": "中文字幕"}],
                "summary": "官方条目仅附带简短预告片花，用于验证跨聚合源按番号直连检索。",
                "can_play": False,
                "preview_video_url": "https://cdn.example.invalid/preview/demo01.mp4",
                "magnets_count": 1,
                "reviews_count": 1,
            }
        }

    def movie_magnets(self, _movie_id: str):
        return [
            {
                "name": "DEMO-101-1080P-SUB.mp4",
                "hash": "0123456789abcdef0123456789abcdef01234567",
                "size": 2048.0,
                "cnsub": True,
                "hd": True,
                "files_count": 1,
                "created_at": "2026-08-01",
                "magnet_uri": "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567",
                "pikpak_url": "https://cloud.example.invalid/s/demo01",
            }
        ]

    def movie_reviews(self, _movie_id: str, page: int = 1, limit: int = 20):
        del page, limit
        return [
            {
                "username": "样本读者甲",
                "content": "排版紧凑清晰，四套主题下文字对比度均衡。",
                "score": 5,
                "likes_count": 9,
                "created_at": "2026-08-03",
                "status_title": "已看",
            }
        ]

    def related_lists(self, _movie_id: str):
        return [{"id": 1, "name": "离线校验片单", "movies_count": 8, "views_count": 120}]


# ---------------------------------------------------------------------------
# 1. API Backup Mirror Discovery, Whitelist + Anti-SSRF & Failover Health
# ---------------------------------------------------------------------------


def test_startup_extracts_verified_https_api_mirrors_and_blocks_ssrf() -> None:
    startup_payload = {
        "settings": {
            "VERSION": "1.9.44|1",
            "WEB_HOST": "https://javdb581.com",
            "API_HOSTS": [
                "https://jdforrepam.com",
                "https://api2.jdforrepam.com/api/v1",
                "https://jdforrepam2.com",
                "https://api1.javdb581.com",
                # Insecure / SSRF / attacker vectors that MUST be rejected:
                "http://insecure.jdforrepam.com",
                "//scheme-rel.jdforrepam.com",
                "https://api3.jdforrepam.com:8443",
                "https://user:secret@api4.jdforrepam.com",
                "https://127.0.0.1/api/v1",
                "https://10.0.0.1",
                "https://192.168.1.10",
                "https://169.254.169.254/latest/meta-data",
                "https://[::1]",
                "https://localhost",
                "https://api.internal",
                "https://jdforrepam.com.evil.example.com",
                "https://evil.example.com",
                "https://javdb581.com",
            ],
            "NOTICE": "备用接口 https://bak.jdforrepam.com，禁止 http://plain.jdforrepam.com",
        }
    }

    extracted = extract_official_api_hosts_from_startup(startup_payload)
    assert extracted == [
        "jdforrepam.com",
        "api2.jdforrepam.com",
        "jdforrepam2.com",
        "api1.javdb581.com",
        "bak.jdforrepam.com",
    ]
    # Primary domain jdforrepam.com ALWAYS stays first by default
    assert allowed_api_hosts()[0] == PRIMARY_API_HOST
    assert allowed_api_hosts() == (
        "jdforrepam.com",
        "api2.jdforrepam.com",
        "jdforrepam2.com",
        "api1.javdb581.com",
        "bak.jdforrepam.com",
    )

    for forbidden in (
        "http://api2.jdforrepam.com",
        "//api2.jdforrepam.com",
        "https://api2.jdforrepam.com:8443",
        "https://admin:pw@api2.jdforrepam.com",
        "https://127.0.0.1",
        "127.0.0.1",
        "169.254.169.254",
        "localhost",
        "api.jdforrepam.local",
        "javdb581.com",
        "jdforrepam.com.attacker.org",
    ):
        assert not is_official_api_host(forbidden), f"SSRF/whitelist failed to block {forbidden!r}"


def test_api_client_failover_on_timeout_and_5xx_with_latency_health_ranking(tmp_path: Path) -> None:
    before_files = list(tmp_path.rglob("*"))
    startup_envelope = {
        "success": 1,
        "data": {
            "settings": {
                "API_HOSTS": [
                    "https://api-slow.jdforrepam.com",
                    "https://api-fast.jdforrepam.com",
                    "http://downgrade.jdforrepam.com",
                    "https://127.0.0.1",
                ]
            }
        },
    }
    movies_ok = {
        "success": 1,
        "data": {"movies": [{"id": "m1", "number": "DEMO-101", "title": "样本一"}]},
    }

    client = JavdbApiClient()
    session = _ScriptedSession(
        [
            # 1) startup() succeeds on primary jdforrepam.com and registers 2 verified HTTPS backups
            _FakeHttpResponse(200, startup_envelope),
            # 2) latest_movies(): primary times out -> api-slow returns 503 -> api-fast returns 200!
            requests.Timeout("primary read timed out"),
            _FakeHttpResponse(503, {"message": "gateway unavailable"}),
            _FakeHttpResponse(200, movies_ok),
            # 3) Next call when primary returns 502: health memory ranks api-fast AHEAD of api-slow!
            _FakeHttpResponse(502, {"message": "bad gateway"}),
            _FakeHttpResponse(200, movies_ok),
            # 4) Business 4xx / auth error on primary MUST NOT retry on backup mirrors
            _FakeHttpResponse(
                200,
                {"success": 0, "action": "InvalidCaptcha", "message": "验证码错误"},
            ),
        ]
    )
    client._session = session

    s_data = client.startup()
    assert "settings" in s_data
    assert client.candidate_api_hosts() == (
        "jdforrepam.com",
        "api-slow.jdforrepam.com",
        "api-fast.jdforrepam.com",
    )

    res1 = client.latest_movies()
    assert len(res1["movies"]) == 1
    assert client.last_used_host == "api-fast.jdforrepam.com"
    assert [c["url"].split("/api/")[0] for c in session.calls[1:4]] == [
        "https://jdforrepam.com",
        "https://api-slow.jdforrepam.com",
        "https://api-fast.jdforrepam.com",
    ]

    slow_health = get_api_host_health("api-slow.jdforrepam.com")
    fast_health = get_api_host_health("api-fast.jdforrepam.com")
    assert slow_health is not None and slow_health.consecutive_failures == 1 and slow_health.cooldown_until > 0
    assert fast_health is not None and fast_health.success_count == 1 and fast_health.consecutive_failures == 0

    # Primary jdforrepam.com remains default index 0, but api-fast now ranks ahead of api-slow!
    assert client.candidate_api_hosts() == (
        "jdforrepam.com",
        "api-fast.jdforrepam.com",
        "api-slow.jdforrepam.com",
    )

    res2 = client.latest_movies()
    assert len(res2["movies"]) == 1
    assert [c["url"].split("/api/")[0] for c in session.calls[4:6]] == [
        "https://jdforrepam.com",
        "https://api-fast.jdforrepam.com",
    ]

    # Among two healthy backups with different latencies, lower EWMA latency wins
    record_api_host_outcome("api-slow.jdforrepam.com", ok=True, latency_ms=340.0, status_code=200)
    record_api_host_outcome("api-fast.jdforrepam.com", ok=True, latency_ms=28.0, status_code=200)
    assert ordered_api_hosts() == (
        "jdforrepam.com",
        "api-fast.jdforrepam.com",
        "api-slow.jdforrepam.com",
    )

    # Business error (InvalidCaptcha) raises immediately without failing over to backups
    calls_before = len(session.calls)
    with pytest.raises(JavdbApiError) as exc_info:
        client.login_with_captcha("member@example.com", "pw", "ckey-1", "bad")
    assert exc_info.value.action == "InvalidCaptcha"
    assert len(session.calls) == calls_before + 1

    # Zero disk persistence
    client.close()
    assert list(tmp_path.rglob("*")) == before_files


def test_two_stage_captcha_signature_preserved_and_ram_catalog_prewarm(tmp_path: Path) -> None:
    # Verify exact frozen signatures of fetch_login_captcha and login_with_captcha
    sig_fetch = inspect.signature(JavdbApiClient.fetch_login_captcha)
    assert list(sig_fetch.parameters.keys()) == ["self", "cancel_check"]
    sig_login = inspect.signature(JavdbApiClient.login_with_captcha)
    assert list(sig_login.parameters.keys()) == [
        "self",
        "username",
        "password",
        "captcha_key",
        "captcha_code",
        "cancel_check",
    ]
    assert API_BASE_URL == "https://jdforrepam.com"

    b64_gif = base64.b64encode(_MINIMAL_GIF89A).decode("ascii")
    client = JavdbApiClient(backup_hosts=("https://api2.jdforrepam.com",))
    client._session = _ScriptedSession(
        [
            requests.ConnectionError("primary reset"),
            _FakeHttpResponse(
                200,
                {
                    "success": 1,
                    "data": {
                        "captcha_type": "image",
                        "captcha_key": "ck-s23",
                        "image": b64_gif,
                        "expires_in": 300,
                    },
                },
            ),
            _FakeHttpResponse(
                200,
                {
                    "success": 1,
                    "data": {"token": "ram-jwt-s23", "user": {"username": "tester"}},
                },
            ),
            _FakeHttpResponse(
                200,
                {"success": 1, "data": {"movies": [{"id": "a1", "number": "DEMO-101", "title": "A"}]}},
            ),
        ]
    )
    captcha = client.fetch_login_captcha()
    assert captcha.captcha_key == "ck-s23" and captcha.image_bytes == _MINIMAL_GIF89A
    tok, _data = client.login_with_captcha("tester", "secret", "ck-s23", "12345")
    assert tok == "ram-jwt-s23" and client.has_token

    warmed = client.prewarm_catalog_cache(filters=(("all", "all"),))
    assert "all:all" in warmed
    cached = client.get_prewarmed_catalog(type="all", filter_by="all", page=1)
    assert cached is not None and cached["movies"][0]["number"] == "DEMO-101"

    # Clearing or rotating token immediately wipes prewarmed RAM cache; zero disk files created
    client.clear_token()
    assert client.get_prewarmed_catalog(type="all", filter_by="all", page=1) is None
    assert not client.has_token
    client.close()
    assert [p for p in tmp_path.rglob("*") if p.is_file()] == []


# ---------------------------------------------------------------------------
# 2. Cross-Portal Movie Code Search Button & Signal Passthrough
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("detail", "item", "fallback", "expected"),
    [
        ({"number": "DEMO-101", "title": "深空观测样本"}, None, "", "DEMO-101"),
        ({"code": "  stars-808  "}, None, "", "STARS-808"),
        ({"number": "[中字] mida-912 剧场版"}, None, "", "MIDA-912"),
        ({"number": "", "title": "FC2 PPV 4567890 样本"}, None, "", "FC2-PPV-4567890"),
        ({"number": "010124_001"}, None, "", "010124_001"),
        ({"number": "JavDB DEMO-205"}, None, "", "DEMO-205"),
        (
            {"number": "", "title": "2026-08-01 纯标题"},
            CinemaItem(key="k", title="DEMO-303 样本", source_id="s", source_name="影库"),
            "",
            "DEMO-303",
        ),
        ({"number": "—", "title": "2026-08-01 无番号条目"}, None, "", ""),
    ],
)
def test_extract_clean_movie_code_cases(detail, item, fallback, expected) -> None:
    code = extract_clean_movie_code(detail, item, fallback_number=fallback)
    assert code == expected
    assert not FORBIDDEN_DISCLOSURE_RE.search(code)


def test_detail_cross_search_button_emits_clean_code_to_section_page(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bridge_mod, "webengine_available", lambda: False)
    stub_api = _OfflineDetailStubClient()
    monkeypatch.setattr(ws_mod, "JavdbApiClient", lambda proxy_getter=None: stub_api)
    monkeypatch.setattr(ws_mod, "JavdbCredentialStore", _FakeCredStore)

    poster_png = _make_mock_poster_png("DEMO-101")
    monkeypatch.setattr(
        ws_mod._JavdbWorkspaceController,
        "_fetch_poster_bytes",
        lambda self, _url: poster_png,
    )

    section = ws_mod.JavdbSectionPage()
    ctrl = section._controller
    try:
        section.resize(980, 640)
        section.show()
        qapp.processEvents()

        sample_item = CinemaItem(
            key="demo:demo01",
            title="DEMO-101 深空观测样本一号",
            source_id="demo",
            source_name="影库",
            vod_id="demo01",
            remarks="DEMO-101 · 118 分钟 · ★ 4.7分",
            poster_url="https://cdn.example.invalid/cover/demo01.png",
            detail_url="https://portal.example.invalid/v/demo01",
        )
        ctrl.cinema_stage.apply_catalog_result(
            JavdbCatalogResult(state=JavdbPageState.OK, items=(sample_item,), authenticated=False)
        )
        ctrl.cinema_stage.item_selected.emit(sample_item)
        detail = section._detail_page
        assert detail is not None
        assert _wait_until(qapp, lambda: detail.state == "content")

        cross_btn = detail.findChild(QPushButton, "dbDetailCrossSearchBtn")
        assert cross_btn is not None and cross_btn.isVisible()
        assert cross_btn.text() == "聚合源搜正片"
        tip = cross_btn.toolTip()
        assert 0 < len(tip) <= 20, f"tooltip length out of range: {tip!r}"
        assert not FORBIDDEN_DISCLOSURE_RE.search(cross_btn.text())
        assert not FORBIDDEN_DISCLOSURE_RE.search(tip)
        assert not FORBIDDEN_DISCLOSURE_RE.search(cross_btn.accessibleName())

        # Official play is disabled (can_play=False, preview-only), yet cross-portal search CTA is enabled!
        assert not detail._play_btn.isEnabled()
        assert detail._preview_btn.isVisible()
        assert cross_btn.isEnabled()

        detail_codes: list[str] = []
        section_codes: list[str] = []
        detail.request_cross_portal_search.connect(detail_codes.append)
        section.cross_section_search_requested.connect(section_codes.append)

        QTest.mouseClick(cross_btn, Qt.LeftButton)
        qapp.processEvents()

        assert detail_codes == ["DEMO-101"]
        assert section_codes == ["DEMO-101"]
    finally:
        section.shutdown()
        section.close()
        section.deleteLater()
        _flush_qt(qapp)


# ---------------------------------------------------------------------------
# 3. Shimmer Skeleton (load_ui=True/False), Zero Hex, Player Clamping & 4-Theme WCAG
# ---------------------------------------------------------------------------


def test_detail_page_shimmer_skeleton_and_load_ui_flag(qapp: QApplication) -> None:
    set_force_motion_for_tests(True)
    studio_theme.apply("obsidian", app=qapp, reduced_motion=False)

    # 1) load_ui=False stays deterministically on animated shimmer skeleton with zero worker threads
    stub_idle = _OfflineDetailStubClient()
    page_deferred = DbDetailPage(stub_idle, "demo01", load_ui=False)
    try:
        page_deferred.resize(520, 640)
        page_deferred.show()
        qapp.processEvents()

        assert page_deferred.state == "loading"
        assert page_deferred._stack.currentIndex() == 0
        assert isinstance(page_deferred.loading_skeleton, ShimmerSkeleton)
        assert page_deferred.loading_skeleton.isVisible()
        assert page_deferred.loading_skeleton.is_animating()
        assert page_deferred._workers == []

        pix_obs = page_deferred.grab()
        studio_theme.apply("alabaster", app=qapp, reduced_motion=False)
        qapp.processEvents()
        pix_ala = page_deferred.grab()
        assert not pix_obs.isNull() and not pix_ala.isNull()
        assert pix_obs.toImage() != pix_ala.toImage()

        # Calling reload() transitions cleanly from shimmer skeleton to content and stops animation (0% idle CPU)
        page_deferred.reload()
        assert _wait_until(qapp, lambda: page_deferred.state == "content")
        qapp.processEvents()
        assert not page_deferred.loading_skeleton.isVisible()
        assert not page_deferred.loading_skeleton.is_animating()
    finally:
        page_deferred.shutdown()
        assert not page_deferred.loading_skeleton.is_animating()
        page_deferred.close()
        page_deferred.deleteLater()
        _flush_qt(qapp)

    # 2) load_ui=True (default) shows shimmer skeleton during in-flight load, then settles to content
    stub_slow = _OfflineDetailStubClient(delay_s=0.18)
    page_auto = DbDetailPage(stub_slow, "demo01", load_ui=True)
    try:
        page_auto.resize(520, 640)
        page_auto.show()
        qapp.processEvents()
        assert page_auto.state == "loading"
        assert page_auto.loading_skeleton.isVisible()
        assert _wait_until(qapp, lambda: page_auto.state == "content")
        assert not page_auto.loading_skeleton.is_animating()
    finally:
        page_auto.shutdown()
        page_auto.close()
        page_auto.deleteLater()
        _flush_qt(qapp)


def test_zero_hardcoded_hex_and_pure_utf8_lf_across_s23_modules() -> None:
    offenders: list[str] = []
    for rel in S23_MODULES:
        path = REPO_ROOT / rel
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM forbidden in {rel}"
        assert b"\r" not in raw, f"CRLF forbidden in {rel}"
        text = raw.decode("utf-8")
        for lineno, line in enumerate(text.splitlines(), 1):
            for match in HARDCODED_HEX_RE.finditer(line):
                offenders.append(f"{rel}:{lineno}: {match.group(0)} -> {line.strip()}")
    assert not offenders, "Hardcoded hex literals found:\n" + "\n".join(offenders)


def test_player_window_multi_monitor_hidpi_clamping_and_four_themes(qapp: QApplication) -> None:
    primary = QRect(0, 0, 1920, 1040)
    secondary_hidpi = QRect(1920, 120, 1280, 680)  # e.g. 200% DPI scaled secondary display
    compact_hidpi = QRect(0, 0, 680, 440)           # logical area smaller than MIN_SIZE (720x480)

    # 1) Disconnected 3rd monitor geometry (x=3840) clamps & centers onto fallback primary screen
    offscreen_saved = QRect(3840, -300, 1400, 900)
    clamped_off = clamp_window_rect_to_screens(
        offscreen_saved,
        [primary, secondary_hidpi],
        fallback_rect=primary,
    )
    assert primary.contains(clamped_off)
    assert clamped_off.size() == QSize(1400, 900)

    # 2) Window partially spilling off bottom-right of High-DPI secondary monitor clamps strictly inside it
    oversized_on_sec = QRect(2100, 50, 1600, 960)
    clamped_sec = clamp_window_rect_to_screens(
        oversized_on_sec,
        [primary, secondary_hidpi],
        fallback_rect=primary,
    )
    assert secondary_hidpi.contains(clamped_sec)
    assert clamped_sec.width() == 1280 and clamped_sec.height() == 680

    # 3) Extreme High-DPI logical viewport smaller than MIN_SIZE shrinks gracefully without overflowing
    clamped_compact = clamp_window_rect_to_screens(
        QRect(-100, -80, 1120, 680),
        [compact_hidpi],
        fallback_rect=compact_hidpi,
        min_size=MIN_SIZE,
    )
    assert compact_hidpi.contains(clamped_compact)
    assert clamped_compact.size() == compact_hidpi.size()

    # 4) JavdbPlayerWindow live 4-theme consistency, WCAG contrast & disclosure gate
    win = JavdbPlayerWindow(lambda: None)
    try:
        win.player.play_episode = lambda *_a, **_kw: True
        sample_it = CinemaItem(
            key="k1",
            title="DEMO-101 样本标题",
            source_id="demo",
            source_name="影库",
            vod_id="demo01",
            remarks="DEMO-101 · 118 分钟",
        )
        cand = JavdbStreamCandidate(url="https://cdn.example.invalid/hls/demo01.m3u8", label="线路 1", kind="full")
        assert win.play(sample_it, [cand], headers_for=lambda _u: {})
        win.resize(1120, 680)
        qapp.processEvents()

        assert not FORBIDDEN_DISCLOSURE_RE.search(win.windowTitle())
        for w in win.findChildren(QWidget):
            for attr in ("text", "toolTip", "accessibleName"):
                fn = getattr(w, attr, None)
                if callable(fn):
                    val = str(fn() or "")
                    assert not FORBIDDEN_DISCLOSURE_RE.search(val), f"player leak in {w.objectName()}: {val!r}"

        for theme_name in STUDIO_THEMES:
            studio_theme.apply(theme_name, app=qapp)
            qapp.processEvents()
            assert studio_theme.token("bg") in win.styleSheet()
            for check_w in (win.back_btn, win.sleep_btn, win.queue_sec.header):
                assert check_w.isVisible()
                bg, fg, ratio = _sample_widget_contrast(win, check_w)
                assert ratio >= 4.5, (
                    f"[{theme_name}] player {check_w.objectName()} contrast {ratio:.2f} < 4.5 "
                    f"(bg={bg.name()}, fg={fg.name()})"
                )
            win.help_card.toggle()
            qapp.processEvents()
            assert win.help_card.close_btn.isVisible()
            bg, fg, ratio = _sample_widget_contrast(win, win.help_card.close_btn)
            assert ratio >= 4.5, (
                f"[{theme_name}] player help close contrast {ratio:.2f} < 4.5 "
                f"(bg={bg.name()}, fg={fg.name()})"
            )
            win.help_card.dismiss()
            qapp.processEvents()
    finally:
        win.shutdown()
        _flush_qt(qapp)


def test_s23_detail_four_themes_wcag_disclosure_and_screenshots(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bridge_mod, "webengine_available", lambda: False)
    stub_api = _OfflineDetailStubClient()
    monkeypatch.setattr(ws_mod, "JavdbApiClient", lambda proxy_getter=None: stub_api)
    monkeypatch.setattr(ws_mod, "JavdbCredentialStore", _FakeCredStore)

    poster_png = _make_mock_poster_png("DEMO-101")
    monkeypatch.setattr(
        ws_mod._JavdbWorkspaceController,
        "_fetch_poster_bytes",
        lambda self, _url: poster_png,
    )

    page = ws_mod.JavdbSectionPage()
    ctrl = page._controller
    try:
        page.resize(1040, 680)
        page.show()
        qapp.processEvents()

        items = (
            CinemaItem(
                key="demo:demo01",
                title="DEMO-101 深空观测样本一号",
                source_id="demo",
                source_name="影库",
                vod_id="demo01",
                remarks="DEMO-101 · ★ 4.7分",
                poster_url="https://cdn.example.invalid/cover/demo01.png",
                detail_url="https://portal.example.invalid/v/demo01",
            ),
            CinemaItem(
                key="demo:demo02",
                title="DEMO-102 极地航线样本二号",
                source_id="demo",
                source_name="影库",
                vod_id="demo02",
                remarks="DEMO-102 · ★ 4.5分",
                poster_url="https://cdn.example.invalid/cover/demo02.png",
                detail_url="https://portal.example.invalid/v/demo02",
            ),
        )
        ctrl.cinema_stage.apply_catalog_result(
            JavdbCatalogResult(state=JavdbPageState.OK, items=items, authenticated=True, account_hint="demo_reader")
        )
        ctrl.cinema_stage.item_selected.emit(items[0])
        detail = page._detail_page
        assert detail is not None
        assert _wait_until(qapp, lambda: detail.state == "content")

        detail.set_section_expanded("meta", True, animate=False)
        detail.set_section_expanded("magnets", True, animate=False)
        detail.set_section_expanded("reviews", True, animate=False)
        assert _wait_until(
            qapp,
            lambda: bool(detail.findChildren(QFrame, "dbDetailMagnetItem"))
            and bool(detail.findChildren(QFrame, "dbDetailReviewItem")),
        )
        qapp.processEvents()

        # Zero FORBIDDEN_DISCLOSURE_RE hits across every control in section + detail panel
        for w in page.findChildren(QWidget):
            if isinstance(w, (QLabel, QPushButton, QCheckBox, QLineEdit)):
                for val in (w.text(), w.toolTip(), w.accessibleName()):
                    assert not FORBIDDEN_DISCLOSURE_RE.search(val or ""), (
                        f"disclosure leak in {w.objectName()}: {val!r}"
                    )
        for w in detail.findChildren(QWidget):
            tip = (w.toolTip() or "").strip()
            if tip:
                assert len(re.sub(r"\s+", "", tip)) <= 20, f"tooltip > 20 chars on {w.objectName()}: {tip!r}"

        for theme_name in STUDIO_THEMES:
            studio_theme.apply(theme_name, app=qapp)
            qapp.processEvents()

            targets = [
                ("cross_search_btn", detail.findChild(QPushButton, "dbDetailCrossSearchBtn")),
                ("preview_btn", detail.findChild(QPushButton, "dbDetailPreviewBtn")),
                ("detail_title", detail.findChild(QLabel, "dbDetailTitle")),
                ("detail_release", detail.findChild(QLabel, "dbDetailRelease")),
                ("detail_tag", detail.findChild(QLabel, "dbDetailTag")),
                ("chip_sub", detail.findChild(QLabel, "dbDetailChipSub")),
                ("chip_hd", detail.findChild(QLabel, "dbDetailChipHd")),
                ("magnet_copy_btn", detail.findChild(QPushButton, "dbDetailCopyBtn")),
            ]
            for label_key, widget in targets:
                assert widget is not None, f"missing widget {label_key}"
                if detail._scroll.isAncestorOf(widget):
                    detail._scroll.ensureWidgetVisible(widget, 10, 10)
                    qapp.processEvents()
                assert widget.isVisible(), f"widget {label_key} hidden in {theme_name}"
                bg, fg, ratio = _sample_widget_contrast(detail, widget)
                assert ratio >= 4.5, (
                    f"[{theme_name}] {label_key} ({widget.objectName()}) contrast {ratio:.2f} < 4.5 "
                    f"(bg={bg.name()}, fg={fg.name()})"
                )

            detail._scroll.verticalScrollBar().setValue(0)
            qapp.processEvents()
            if theme_name in ("obsidian", "alabaster"):
                _save_s23_screen(page, f"S23_detail_{theme_name}.png", qapp)
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush_qt(qapp)
