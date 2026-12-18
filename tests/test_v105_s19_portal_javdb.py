"""v1.0.5 S19 offline gate: strict token redaction, 4-theme WCAG >= 4.5:1 binding & disclosure gate.

100% offline: uses in-memory fake API clients, fake credential stores, and offscreen Qt rendering.
All fixtures are desensitized and pass FORBIDDEN_DISCLOSURE_RE and tools/privacy_gate.py.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QBuffer, QByteArray, QCoreApplication, QEvent, QIODevice, QPoint, QRect, QUrl, Qt
from PySide6.QtGui import QColor, QFont, QImage, QPainter
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QFrame,
    QLabel,
    QLineEdit,
    QPushButton,
    QWidget,
)

from cozone.core.cinema_models import CinemaItem
from cozone.core.javdb_api import JavdbApiError
from cozone.core.javdb_models import JavdbCatalogResult, JavdbDetailResult, JavdbPageState
from cozone.core.javdb_session import JavdbSessionStore
from cozone.gui.studio import db_detail_sections as detail_sections
from cozone.gui.studio import javdb_login_dialog as login_mod
from cozone.gui.studio import javdb_web_bridge as bridge_mod
from cozone.gui.studio import javdb_workspace as ws_mod
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme

REPO_ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN_DISCLOSURE_RE = re.compile(r"javdb|五击|五次|连点|隐藏入口|隐藏工作区", re.IGNORECASE)

SENSITIVE_SAMPLES: tuple[tuple[str, str], ...] = (
    ("token", "TOK_SECRET_A1B2C3"),
    ("auth", "AUTH_SECRET_D4E5F6"),
    ("authorization", "AUTHZ_SECRET_G7H8I9"),
    ("jwt", "JWT_SECRET_J1K2L3"),
    ("cookie", "COOKIE_SECRET_M4N5O6"),
    ("cf_clearance", "CF_SECRET_P7Q8R9"),
    ("session", "SESS_SECRET_S1T2U3"),
    ("pass", "PASS_SECRET_V4W5X6"),
    ("password", "PWD_SECRET_Y7Z8A9"),
    ("sig", "SIG_SECRET_B1C2D3"),
    ("key", "KEY_SECRET_E4F5G6"),
    ("secret", "SEC_SECRET_H7I8J9"),
)
BARE_JWT_SAMPLE = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJ1c2VyXzAxIn0.SigPayloadSecret99"


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    inst = QApplication.instance() or QApplication([])
    studio_theme.apply("obsidian", app=inst)
    return inst


@pytest.fixture(autouse=True)
def _offline_guard(monkeypatch: pytest.MonkeyPatch):
    import urllib.request
    import requests

    def _forbid(*_args, **_kwargs):
        raise RuntimeError("offline test: external network call forbidden")

    monkeypatch.setattr(requests.Session, "request", _forbid)
    monkeypatch.setattr(urllib.request, "urlopen", _forbid)


def _flush_qt(qapp: QApplication) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    qapp.processEvents()


def _wait(qapp: QApplication, pred, timeout: float = 8.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if pred():
            return True
        time.sleep(0.01)
    qapp.processEvents()
    return bool(pred())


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
    """Render ``root`` and measure dominant background vs peak foreground glyph contrast in ``widget``."""
    img = root.grab().toImage()
    pos = widget.mapTo(root, QPoint(0, 0))
    rect = QRect(pos.x(), pos.y(), widget.width(), widget.height()).intersected(img.rect())
    assert rect.width() > 2 and rect.height() > 2, f"widget {widget.objectName()!r} has empty visible rect {rect}"
    counts: dict[int, int] = {}
    for yy in range(rect.top(), rect.bottom() + 1):
        for xx in range(rect.left(), rect.right() + 1):
            rgb = img.pixel(xx, yy) & 0x00FFFFFF
            counts[rgb] = counts.get(rgb, 0) + 1
    assert counts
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


def _make_mock_poster_png(label: str, accent_hex: str = "#38bdf8") -> bytes:
    img = QImage(360, 220, QImage.Format_ARGB32)
    img.fill(QColor("#182030"))
    p = QPainter(img)
    p.setPen(QColor(accent_hex))
    p.drawRect(8, 8, 344, 204)
    font = QFont()
    font.setPointSize(16)
    font.setBold(True)
    p.setFont(font)
    p.setPen(QColor("#f4f4f6"))
    p.drawText(img.rect(), Qt.AlignCenter, label)
    p.end()
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.WriteOnly)
    img.save(buf, "PNG")
    buf.close()
    return bytes(ba)


def _save_screen(widget: QWidget, filename: str, qapp: QApplication) -> None:
    out_dir = os.environ.get("S19_SCREENS_DIR", "").strip()
    if not out_dir:
        return
    target_dir = Path(out_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    qapp.processEvents()
    pix = widget.grab()
    assert not pix.isNull() and pix.width() > 0 and pix.height() > 0
    assert pix.save(str(target_dir / filename))


class _FakeCredStore:
    def __init__(self, saved=None) -> None:
        self.saved = saved
        self.save_calls: list[tuple] = []
        self.forget_calls = 0

    def load_credentials(self):
        return self.saved

    def save_credentials(self, username, password, *, device_uuid="", remember=False):
        self.save_calls.append((username, password, device_uuid, remember))
        self.saved = SimpleNamespace(
            username=username, password=password, device_uuid=device_uuid, remember=remember
        )

    def forget(self) -> None:
        self.forget_calls += 1
        self.saved = None


class _MockPortalApiClient:
    """Offline fake API client with completely desensitized catalog & detail fixtures."""

    def __init__(self) -> None:
        self.token = ""
        self.device_uuid = ""
        self.closed = False
        self.detail_error: Exception | None = None
        self.play_error: Exception | None = None
        self.login_error: Exception | None = None

    def is_closed(self) -> bool:
        return self.closed

    def set_token(self, token: str) -> None:
        self.token = str(token or "")

    def clear_token(self) -> None:
        self.token = ""

    def set_device_uuid(self, device_uuid: str) -> None:
        self.device_uuid = str(device_uuid or "")

    def close(self) -> None:
        self.closed = True

    def login(self, username: str, password: str):
        if self.login_error is not None:
            raise self.login_error
        return ("tok-offline-sample", {"user": {"id": 101}})

    def latest_movies(self, **_kwargs):
        return {
            "current_page": 1,
            "movies": [
                {
                    "id": "demo01",
                    "number": "DEMO-101",
                    "title": "星海航线样本剧集",
                    "duration": 112,
                    "release_date": "2026-06-15",
                    "score": 4.7,
                },
                {
                    "id": "demo02",
                    "number": "DEMO-102",
                    "title": "北境天文台纪实片",
                    "duration": 96,
                    "release_date": "2026-06-10",
                    "score": 4.4,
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
        if self.detail_error is not None:
            raise self.detail_error
        return {
            "movie": {
                "id": movie_id,
                "number": "DEMO-101",
                "title": "星海航线样本剧集",
                "cover_url": "https://cdn.example.invalid/cover/demo01.png",
                "release_date": "2026-06-15",
                "duration": 112,
                "score": 4.7,
                "director_name": "林远航",
                "maker_name": "星图影业",
                "publisher_name": "晨光发行",
                "series_name": "深空纪录",
                "actors": [{"name": "沈清风"}, {"name": "顾知夏"}],
                "tags": [{"name": "科幻"}, {"name": "高清"}, {"name": "中文字幕"}],
                "summary": "用于离线界面主题对比度与脱敏校验的示例详情简介。",
                "can_play": True,
                "preview_video_url": "https://cdn.example.invalid/preview/demo01.mp4",
                "play_sources": [{"id": 1}],
                "magnets_count": 2,
                "reviews_count": 1,
            }
        }

    def movie_magnets(self, _movie_id: str):
        return [
            {
                "name": "DEMO-101-1080P-SUB.mp4",
                "hash": "abc123def456",
                "size": 2048.0,
                "cnsub": True,
                "hd": True,
                "files_count": 2,
                "created_at": "2026-06-15",
                "magnet_uri": "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567",
                "pikpak_url": "https://cloud.example.invalid/share/demo01",
            },
            {
                "name": "DEMO-101-720P.mp4",
                "hash": "7890fedcba",
                "size": 860.0,
                "cnsub": False,
                "hd": True,
                "files_count": 1,
                "created_at": "2026-06-14",
                "magnet_uri": "magnet:?xt=urn:btih:fedcba9876543210fedcba9876543210fedcba98",
            },
        ]

    def movie_reviews(self, _movie_id: str, page: int = 1, limit: int = 20):
        return [
            {
                "username": "观影者甲",
                "content": "画面与字幕排版清晰，适合全主题阅读校验。",
                "score": 5,
                "likes_count": 18,
                "created_at": "2026-06-16",
                "status_title": "已看",
            }
        ]

    def related_lists(self, _movie_id: str):
        return [{"id": 1, "name": "离线精选合集", "movies_count": 12, "views_count": 320}]

    def play(self, *_args, **_kwargs):
        if self.play_error is not None:
            raise self.play_error
        return {"url": "https://cdn.example.invalid/hls/demo01.m3u8"}


# --------------------------------------------------------------------------- 1. Strict Token Redaction


def test_redact_portal_text_covers_all_sensitive_keys_and_preserves_benign_params() -> None:
    redact = bridge_mod.redact_portal_text

    # Query params + fragment params for every required sensitive keyword
    query = "&".join(f"{k}={v}" for k, v in SENSITIVE_SAMPLES)
    url = f"https://cdn.example.invalid/play?page=2&locale=zh&{query}#token=FRAG_TOK_99&jwt={BARE_JWT_SAMPLE}"
    redacted_url = redact(url)
    for _k, secret in SENSITIVE_SAMPLES:
        assert secret not in redacted_url, f"leaked query secret: {secret}"
    assert BARE_JWT_SAMPLE not in redacted_url
    assert "FRAG_TOK_99" not in redacted_url
    assert "page=2" in redacted_url
    assert "locale=zh" in redacted_url
    assert "[REDACTED]" in redacted_url

    # Inline key=value, key: value, JSON pairs, Bearer/Basic headers, bare JWT, URL credentials
    inline_blob = (
        " ".join(f"{k}={v}" for k, v in SENSITIVE_SAMPLES)
        + "\n"
        + ", ".join(f'"{k}": "{v}"' for k, v in SENSITIVE_SAMPLES)
        + "\nAuthorization: Bearer BEARER_TOK_001"
        + "\nCookie: cf_clearance=CF_HDR_002; _jdb_session=SESS_HDR_003"
        + f"\njwt={BARE_JWT_SAMPLE} | https://alice:PROXY_PASS_004@proxy.example.invalid:8080"
        + "\nauthor=lin keyword=drama state=ok"
    )
    redacted_inline = redact(inline_blob)
    for _k, secret in SENSITIVE_SAMPLES:
        assert secret not in redacted_inline, f"leaked inline secret: {secret}"
    for extra in ("BEARER_TOK_001", "CF_HDR_002", "SESS_HDR_003", "PROXY_PASS_004", BARE_JWT_SAMPLE):
        assert extra not in redacted_inline, f"leaked extra secret: {extra}"
    assert "author=lin" in redacted_inline
    assert "keyword=drama" in redacted_inline
    assert "state=ok" in redacted_inline


def test_web_bridge_console_logs_status_and_exceptions_redact_all_tokens(
    qapp: QApplication, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bridge_mod, "webengine_available", lambda: False)
    store = JavdbSessionStore()
    bridge = bridge_mod.JavdbWebBridge(store)
    try:
        leaked_query = "&".join(f"{k}={v}" for k, v in SENSITIVE_SAMPLES)
        console_msg = (
            f"Uncaught Error token=TOK_JS_1 cf_clearance=CF_JS_2 jwt={BARE_JWT_SAMPLE} "
            f"https://cdn.example.invalid/a.m3u8?{leaked_query}"
        )
        console_src = f"https://site.example.invalid/app.js?session=SESS_SRC_3&key=KEY_SRC_4&sig=SIG_SRC_5"

        with caplog.at_level(logging.DEBUG):
            sanitized = bridge.sanitize_console_message(2, console_msg, 77, console_src)
            bridge._log_bridge_event("network_error", RuntimeError(console_msg), level=logging.WARNING)
            states: list[tuple[str, str]] = []
            auths: list[tuple[bool, str]] = []
            bridge.page_state_changed.connect(lambda c, m: states.append((c, m)))
            bridge.auth_changed.connect(lambda a, h: auths.append((a, h)))
            bridge._emit_page_state("network_error", console_msg)
            bridge._emit_auth_if_changed(True, f"user?token=HINT_TOK_6&cookie=HINT_CK_7")

        combined_logs = "\n".join(rec.getMessage() for rec in caplog.records)
        all_outputs = [sanitized, combined_logs, states[-1][1], auths[-1][1]]
        for output in all_outputs:
            for _k, secret in SENSITIVE_SAMPLES:
                assert secret not in output
            for extra in (
                "TOK_JS_1",
                "CF_JS_2",
                "SESS_SRC_3",
                "KEY_SRC_4",
                "SIG_SRC_5",
                "HINT_TOK_6",
                "HINT_CK_7",
                BARE_JWT_SAMPLE,
            ):
                assert extra not in output
            assert "[REDACTED]" in output
    finally:
        bridge.shutdown()
        bridge.close()
        bridge.deleteLater()
        _flush_qt(qapp)


def test_workspace_logs_network_errors_status_and_exceptions_record_zero_tokens(
    qapp: QApplication, tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cozone.core import settings

    monkeypatch.setattr(settings, "app_dir", lambda: tmp_path)
    monkeypatch.setattr(bridge_mod, "webengine_available", lambda: False)
    stub_api = _MockPortalApiClient()
    monkeypatch.setattr(ws_mod, "JavdbApiClient", lambda proxy_getter=None: stub_api)
    monkeypatch.setattr(ws_mod, "JavdbCredentialStore", _FakeCredStore)

    page = ws_mod.JavdbSectionPage()
    ctrl = page._controller
    try:
        query = "&".join(f"{k}={v}" for k, v in SENSITIVE_SAMPLES)
        raw_err = (
            f"JavdbApiError: HTTP 403 https://api.example.invalid/v1/play?{query} "
            f"Authorization: Bearer WS_BEARER_11 jwt={BARE_JWT_SAMPLE}"
        )

        with caplog.at_level(logging.DEBUG):
            ctrl._on_playback_error_classified("network_error", raw_err)
            ctrl._on_web_page_state_changed("network_error", raw_err)
            ctrl._on_web_auth_changed(True, f"demo?session=WS_SESS_22&cf_clearance=WS_CF_33")
            ctrl._handoff_stream_to_player(f"http://127.0.0.1/bad.m3u8?{query}", False)
            ctrl._on_detail_play_done(
                ctrl._detail_gen,
                None,
                JavdbDetailResult(state=JavdbPageState.NETWORK_ERROR, message=raw_err),
                None,
            )
            ctrl._on_catalog_done(
                ctrl._catalog_gen,
                None,
                None,
                RuntimeError(raw_err),
                1,
            )

        log_dump = "\n".join(rec.getMessage() for rec in caplog.records)
        status_dump = page.auth_panel.status_label.text()
        for blob in (log_dump, status_dump):
            for _k, secret in SENSITIVE_SAMPLES:
                assert secret not in blob, f"secret {secret} leaked into log/status"
            for extra in ("WS_BEARER_11", "WS_SESS_22", "WS_CF_33", BARE_JWT_SAMPLE):
                assert extra not in blob, f"extra secret {extra} leaked"
        assert "[REDACTED]" in log_dump
        assert "[REDACTED]" in status_dump
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush_qt(qapp)


def test_login_dialog_and_detail_sections_err_text_redact_all_tokens(qapp: QApplication) -> None:
    query = "&".join(f"{k}={v}" for k, v in SENSITIVE_SAMPLES)
    raw = f"RuntimeError: failed https://api.example.invalid/m?{query} jwt={BARE_JWT_SAMPLE}"
    cleaned = detail_sections.err_text(raw)
    for _k, secret in SENSITIVE_SAMPLES:
        assert secret not in cleaned
    assert BARE_JWT_SAMPLE not in cleaned
    assert "[REDACTED]" in cleaned

    err_client = _MockPortalApiClient()
    err_client.login_error = JavdbApiError(
        f"login err {query} password=LIVE_PW_999 jwt={BARE_JWT_SAMPLE}",
        state=JavdbPageState.UNAUTHENTICATED,
    )
    dlg = login_mod.JavdbLoginDialog(client=err_client, creds=_FakeCredStore())
    try:
        dlg.show()
        dlg.username_edit.setText("demo_user")
        dlg.password_edit.setText("LIVE_PW_999")
        dlg._on_confirm()
        fb = dlg.findChild(QLabel, "javdbAccountFeedback")
        assert _wait(qapp, lambda: fb is not None and fb.isVisibleTo(dlg))
        text = fb.text()
        for _k, secret in SENSITIVE_SAMPLES:
            assert secret not in text
        assert "LIVE_PW_999" not in text
        assert BARE_JWT_SAMPLE not in text
        assert "[REDACTED]" in text
    finally:
        dlg.shutdown()
        dlg.close()
        dlg.deleteLater()
        _flush_qt(qapp)


# --------------------------------------------------------------------------- 2. 4-Theme Binding & WCAG Contrast >= 4.5:1


def test_theme_binding_contract_on_target_classes() -> None:
    """All target classes define apply_theme() and bind via _bind_theme_changed(self, 'apply_theme')."""
    assert callable(getattr(ws_mod.JavdbSectionPage, "apply_theme", None))
    assert callable(getattr(login_mod.JavdbLoginDialog, "apply_theme", None))
    assert callable(getattr(bridge_mod.JavdbWebBridge, "apply_theme", None))
    assert callable(getattr(detail_sections.FoldSection, "apply_theme", None))
    assert callable(getattr(detail_sections.ElidedLabel, "apply_theme", None))
    assert callable(getattr(detail_sections.CoverLabel, "apply_theme", None))

    for rel in (
        "cozone/gui/studio/javdb_workspace.py",
        "cozone/gui/studio/javdb_login_dialog.py",
        "cozone/gui/studio/db_detail_sections.py",
        "cozone/gui/studio/javdb_web_bridge.py",
    ):
        src = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert '_bind_theme_changed(self, "apply_theme")' in src, f"missing _bind_theme_changed in {rel}"


def test_login_dialog_four_themes_wcag_contrast_and_disclosure_gate(qapp: QApplication) -> None:
    orig_pref = studio_theme._pref
    saved = SimpleNamespace(username="demo_member", password="pw-offline-sample", remember=True, device_uuid="du-1")
    dlg = login_mod.JavdbLoginDialog(client=_MockPortalApiClient(), creds=_FakeCredStore(saved=saved))
    try:
        dlg.resize(460, 380)
        dlg.show()
        dlg._show_feedback("验证提示：请核对凭据信息")
        qapp.processEvents()

        # Disclosure gate: windowTitle + all visible labels/buttons/checkboxes/tooltips
        assert not FORBIDDEN_DISCLOSURE_RE.search(dlg.windowTitle()), dlg.windowTitle()
        for w in dlg.findChildren(QWidget):
            for attr in ("text", "toolTip", "accessibleName", "windowTitle"):
                fn = getattr(w, attr, None)
                if callable(fn):
                    val = str(fn() or "")
                    assert not FORBIDDEN_DISCLOSURE_RE.search(val), f"disclosure leak in {w.objectName()}.{attr}: {val!r}"

        seen_bgs: set[str] = set()
        for theme_name in STUDIO_THEMES:
            studio_theme.apply(theme_name, app=qapp)
            qapp.processEvents()
            qss = dlg.styleSheet()
            assert studio_theme.token("bg") in qss, f"{theme_name} bg missing in login dialog QSS"
            seen_bgs.add(studio_theme.token("bg"))

            for name in (
                "javdbSavedHint",
                "javdbAccountFeedback",
                "javdbLoginFootnote",
                "javdbRememberPwd",
                "javdbConfirmAccountLogin",
                "javdbCancelAccountLogin",
            ):
                child = dlg.findChild(QWidget, name)
                assert child is not None and child.isVisible(), f"{name} missing/hidden"
                bg, fg, ratio = _sample_widget_contrast(dlg, child)
                assert ratio >= 4.5, (
                    f"[{theme_name}] login dialog {name} contrast {ratio:.2f} < 4.5 "
                    f"(bg={bg.name()}, fg={fg.name()})"
                )

            if theme_name in ("obsidian", "alabaster"):
                _save_screen(dlg, f"S19_login_{theme_name}.png", qapp)

        assert len(seen_bgs) == len(STUDIO_THEMES)
    finally:
        dlg.shutdown()
        dlg.close()
        dlg.deleteLater()
        studio_theme.apply(orig_pref, app=qapp)
        _flush_qt(qapp)


def test_workspace_and_detail_sections_four_themes_wcag_940x620_and_disclosure(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cozone.core import settings

    orig_pref = studio_theme._pref
    monkeypatch.setattr(settings, "app_dir", lambda: tmp_path)
    monkeypatch.setattr(bridge_mod, "webengine_available", lambda: False)
    stub_api = _MockPortalApiClient()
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
        page.resize(940, 620)
        page.show()
        qapp.processEvents()

        # Populate offline catalog & open side detail panel at 940x620
        items = (
            CinemaItem(
                key="demo:demo01",
                title="DEMO-101 星海航线样本剧集",
                source_id="demo",
                source_name="影库",
                vod_id="demo01",
                remarks="★ 4.7分",
                poster_url="https://cdn.example.invalid/cover/demo01.png",
                detail_url="https://portal.example.invalid/v/demo01",
            ),
            CinemaItem(
                key="demo:demo02",
                title="DEMO-102 北境天文台纪实片",
                source_id="demo",
                source_name="影库",
                vod_id="demo02",
                remarks="★ 4.4分",
                poster_url="https://cdn.example.invalid/cover/demo02.png",
                detail_url="https://portal.example.invalid/v/demo02",
            ),
        )
        ctrl.cinema_stage.apply_catalog_result(
            JavdbCatalogResult(state=JavdbPageState.OK, items=items, authenticated=True, account_hint="demo_member")
        )
        ctrl.cinema_stage.item_selected.emit(items[0])
        detail = page._detail_page
        assert detail is not None
        assert _wait(qapp, lambda: detail.state == "content")
        detail.set_section_expanded("meta", True, animate=False)
        detail.set_section_expanded("magnets", True, animate=False)
        detail.set_section_expanded("reviews", True, animate=False)
        assert _wait(
            qapp,
            lambda: bool(detail.findChildren(QFrame, "dbDetailMagnetItem"))
            and bool(detail.findChildren(QFrame, "dbDetailReviewItem")),
        )
        qapp.processEvents()

        # Layout fit at 940x620
        assert page.width() == 940 and page.height() == 620
        assert page.panel_state == "side"
        assert detail.isVisible() and detail.width() >= 420

        # Disclosure gate across the entire rendered JavdbSectionPage + DbDetailPage subtree
        for w in page.findChildren(QWidget):
            if isinstance(w, (QLabel, QPushButton, QCheckBox, QLineEdit)):
                for val in (w.text(), w.toolTip(), w.accessibleName()):
                    assert not FORBIDDEN_DISCLOSURE_RE.search(val or ""), (
                        f"disclosure leak in {w.objectName()}: {val!r}"
                    )

        # Verify all 4 themes: dynamic theme switching, QSS refresh, and rendered WCAG >= 4.5:1
        for theme_name in STUDIO_THEMES:
            studio_theme.apply(theme_name, app=qapp)
            qapp.processEvents()
            assert studio_theme.token("bg") in page.styleSheet()

            # Check FoldSections update their own stylesheets
            for sec in detail.findChildren(detail_sections.FoldSection):
                assert studio_theme.token("divider") in sec.styleSheet()

            # Verify detail table labels, badges, source rows, primary play button, session hint >= 4.5:1
            check_targets = [
                ("session_hint", page.auth_panel.session_hint_lbl),
                ("detail_title", detail.findChild(QLabel, "dbDetailTitle")),
                ("detail_play_btn", detail.findChild(QPushButton, "dbDetailPlayBtn")),
                ("detail_queue_btn", detail.findChild(QPushButton, "dbDetailQueueBtn")),
                ("detail_release", detail.findChild(QLabel, "dbDetailRelease")),
                ("detail_director", detail.findChild(QLabel, "dbDetailDirector")),
                ("detail_tag", detail.findChild(QLabel, "dbDetailTag")),
                ("chip_sub", detail.findChild(QLabel, "dbDetailChipSub")),
                ("chip_hd", detail.findChild(QLabel, "dbDetailChipHd")),
                ("chip_pikpak", detail.findChild(QLabel, "dbDetailChipPikpak")),
                ("magnet_name", detail.findChild(QLabel, "dbDetailMagnetName")),
                ("magnet_copy_btn", detail.findChild(QPushButton, "dbDetailCopyBtn")),
            ]
            for label_key, widget in check_targets:
                assert widget is not None, f"missing widget {label_key}"
                # Ensure target widget inside scroll area is scrolled into view before pixel sampling
                if detail._scroll.isAncestorOf(widget):
                    detail._scroll.ensureWidgetVisible(widget, 10, 10)
                    qapp.processEvents()
                if not widget.isVisible():
                    continue
                sample_root = detail if detail.isAncestorOf(widget) else page
                bg, fg, ratio = _sample_widget_contrast(sample_root, widget)
                assert ratio >= 4.5, (
                    f"[{theme_name}] {label_key} ({widget.objectName()}) contrast {ratio:.2f} < 4.5 "
                    f"(bg={bg.name()}, fg={fg.name()})"
                )

            # Scroll back to top for clean representative screenshot at 940x620
            detail._scroll.verticalScrollBar().setValue(0)
            qapp.processEvents()
            _save_screen(page, f"S19_workspace_detail_{theme_name}_940x620.png", qapp)
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        studio_theme.apply(orig_pref, app=qapp)
        _flush_qt(qapp)


def test_fold_section_and_elided_label_standalone_four_themes(qapp: QApplication) -> None:
    orig_pref = studio_theme._pref
    sec = detail_sections.FoldSection("meta", "影片信息", "dbDetailMeta")
    lbl = detail_sections.ElidedLabel("示例摘要文本", "dbDetailReviewUser")
    sec.body_layout.addWidget(lbl)
    sec.set_expanded(True, animate=False)
    sec.set_summary("示例导演 · 示例演员")
    sec.resize(440, 140)
    sec.show()
    try:
        for theme_name in STUDIO_THEMES:
            studio_theme.apply(theme_name, app=qapp)
            qapp.processEvents()
            assert studio_theme.token("text") in sec.styleSheet()
            for name, target in (("title", sec.title_label), ("summary", sec.summary_label), ("body_elided", lbl)):
                bg, fg, ratio = _sample_widget_contrast(sec, target)
                assert ratio >= 4.5, f"[{theme_name}] standalone FoldSection {name} contrast {ratio:.2f} < 4.5"
    finally:
        sec.close()
        sec.deleteLater()
        studio_theme.apply(orig_pref, app=qapp)
        _flush_qt(qapp)


# --------------------------------------------------------------------------- 3. Lazy WebEngine & Disclosure / Security


def test_zero_top_level_eager_webengine_imports() -> None:
    script = (
        "import sys\n"
        "import cozone.gui.studio.db_detail_sections\n"
        "import cozone.gui.studio.javdb_login_dialog\n"
        "import cozone.gui.studio.javdb_web_bridge\n"
        "import cozone.gui.studio.javdb_workspace\n"
        "assert 'PySide6.QtWebEngineCore' not in sys.modules, 'eager QtWebEngineCore import'\n"
        "assert 'PySide6.QtWebEngineWidgets' not in sys.modules, 'eager QtWebEngineWidgets import'\n"
        "print('LAZY-WEBENGINE-OK')\n"
    )
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", script],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        timeout=120,
    )
    out = proc.stdout.decode("utf-8", "replace")
    assert proc.returncode == 0, f"{out}\n{proc.stderr.decode('utf-8', 'replace')}"
    assert "LAZY-WEBENGINE-OK" in out


def test_live_webengine_console_message_redacts_all_tokens_and_suppresses_qt_log(
    qapp: QApplication, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When QtWebEngine is present, SitePage.javaScriptConsoleMessage redacts tokens & never leaks to Qt logs."""
    from PySide6.QtCore import qInstallMessageHandler

    engine = pytest.importorskip("PySide6.QtWebEngineWidgets")
    monkeypatch.setattr(engine.QWebEngineView, "load", lambda *_args, **_kwargs: None)

    bridge = bridge_mod.JavdbWebBridge(JavdbSessionStore())
    qt_messages: list[str] = []
    prev_handler = qInstallMessageHandler(lambda _t, _c, txt: qt_messages.append(str(txt)))
    try:
        assert bridge.is_available
        page = bridge.view_widget().page()
        level = page.JavaScriptConsoleMessageLevel.ErrorMessageLevel
        query = "&".join(f"{k}={v}" for k, v in SENSITIVE_SAMPLES)
        msg = f"JS error token=LIVE_JS_1 jwt={BARE_JWT_SAMPLE} https://cdn.example.invalid/x?{query}"
        src = "https://cdn.example.invalid/bundle.js?cf_clearance=LIVE_CF_2&session=LIVE_SESS_3"

        with caplog.at_level(logging.DEBUG):
            page.javaScriptConsoleMessage(level, msg, 19, src)

        log_text = "\n".join(rec.getMessage() for rec in caplog.records)
        qt_text = "\n".join(qt_messages)
        for blob in (log_text, qt_text, getattr(page, "_last_console_event", "")):
            for _k, secret in SENSITIVE_SAMPLES:
                assert secret not in blob
            for extra in ("LIVE_JS_1", "LIVE_CF_2", "LIVE_SESS_3", BARE_JWT_SAMPLE):
                assert extra not in blob
        assert "[REDACTED]" in log_text
        assert not any("JS error" in m for m in qt_messages)
    finally:
        qInstallMessageHandler(prev_handler)
        bridge.shutdown()
        bridge.close()
        bridge.deleteLater()
        _flush_qt(qapp)
