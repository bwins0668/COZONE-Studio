"""Contract tests for Studio 8.0 Wave 4 P9: Player/Pill Sync, Lightbox Compare/Doc, Sniff Bridge & LAN Remote."""
from __future__ import annotations

import re
import time
import zipfile

from PySide6.QtCore import Qt
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication
import requests

from cozone.core import lan_remote
from cozone.core.lan_remote import LanRemoteServer, PinAttemptLimiter
from cozone.core.settings import Settings
from cozone.gui.studio.engine_host import StudioHost
from cozone.gui.studio.library_lightbox import LightboxOverlay, extract_document_preview
from cozone.gui.studio.mini_pill import MiniFloatingPill
from cozone.gui.studio.page_sniff import SniffStudioPage
from cozone.gui.studio.widgets import MiniNowPlayingCard


def _app():
    return QApplication.instance() or QApplication([])


def test_p9_mini_now_playing_progress_and_pill_snap_peek() -> None:
    _app()
    card = MiniNowPlayingCard()
    card.set_track_state("Night Drive", "Artist A", True, True, progress_pct=42.5)
    assert card._track_pct == 42.5
    card.set_progress_pct(78.0)
    assert card._track_pct == 78.0
    card.close()
    card.deleteLater()

    pill = MiniFloatingPill()
    pill.set_now_playing_hint("Night Drive")
    pill.update_metrics(speed_bps=0, running=0, queued=0, avg_pct=0, paused=False)
    pill._hover_peek = True
    pill.update_metrics(speed_bps=0, running=0, queued=0, avg_pct=0, paused=False)
    assert "正在播放音乐" in pill.speed_lbl.text()

    pill.move(4, 10)
    pill.snap_to_screen_edge(margin=8, threshold=24)
    assert pill.x() >= 8
    pill.close()
    pill.deleteLater()


def test_p9_lightbox_compare_doc_preview_and_frame_capture(tmp_path) -> None:
    _app()
    img1 = tmp_path / "a.png"
    img2 = tmp_path / "b.png"
    for p, col in ((img1, 0xFFCC4444), (img2, 0xFF44CC88)):
        im = QImage(80, 60, QImage.Format_ARGB32)
        im.fill(col)
        im.save(str(p), "PNG")

    txt_doc = tmp_path / "notes.md"
    txt_doc.write_text("# Chapter 1\nStudio 8.0 reader test", encoding="utf-8")

    epub_doc = tmp_path / "book.epub"
    with zipfile.ZipFile(epub_doc, "w") as zf:
        zf.writestr("content.opf", '<package xmlns:dc="http://purl.org/dc/elements/1.1/"><metadata><dc:title>My EPUB Book</dc:title></metadata></package>')
        zf.writestr("toc.ncx", "<ncx><navMap><navPoint><navLabel><text>Intro</text></navLabel></navPoint></navMap></ncx>")

    assert "Chapter 1" in extract_document_preview(str(txt_doc))
    epub_txt = extract_document_preview(str(epub_doc))
    assert "My EPUB Book" in epub_txt and "Intro" in epub_txt

    lb = LightboxOverlay()
    lb._files = [{"path": str(img1)}, {"path": str(img2)}, {"path": str(txt_doc)}]
    lb._file_idx = 0
    lb._render_current_file()
    assert lb.compare_btn.isEnabled()

    lb._toggle_compare_next(True)
    comp_pix = lb.preview_lbl.source_pixmap()
    assert comp_pix is not None and comp_pix.width() > 80

    saved_frame = lb.capture_current_frame()
    assert saved_frame and saved_frame.endswith(".png")

    lb._file_idx = 2
    lb._render_current_file()
    assert lb._stage_stack.currentWidget() is lb.doc_preview
    assert "Studio 8.0 reader test" in lb.doc_preview.toPlainText()
    lb.close()
    lb.deleteLater()


def test_p9_sniff_bridge_badge_and_lan_remote_delta_media(tmp_path, monkeypatch) -> None:
    _app()
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    s = Settings(out_dir=str(tmp_path / "dl"), auto_update_kernel=False, motion_mode="reduced")
    host = StudioHost(s)
    try:
        sniff = SniffStudioPage(host)
        sniff.set_bridge_status(19765, active=True)
        assert "19765" in sniff.bridge_badge.text()
        sniff.set_bridge_status(0, active=False)
        assert sniff.bridge_badge._role == "warn"
        sniff.shutdown()
        sniff.close()
        sniff.deleteLater()
    finally:
        host.shutdown()

    media_dir = tmp_path / "dl"
    media_dir.mkdir(parents=True, exist_ok=True)
    clip = media_dir / "sample.mp3"
    clip.write_bytes(b"ID3_SAMPLE_BYTES")
    secret = tmp_path / "outside.txt"
    secret.write_text("do_not_leak", encoding="utf-8")

    tasks = [
        {"id": "old", "status": "done", "title": "Old", "updated_at": 100.0},
        {"id": "new", "status": "running", "title": "New", "updated_at": 200.0},
    ]
    srv = LanRemoteServer(
        tasks_provider=lambda: tasks,
        media_root_provider=lambda: str(media_dir),
        port=0,
        bind_host="127.0.0.1",
    )
    url, pin = srv.start()
    try:
        assert "搜索网盘" in requests.get(f"http://127.0.0.1:{srv.port}/", timeout=3).text
        r_delta = requests.get(
            f"http://127.0.0.1:{srv.port}/api/tasks?since=150",
            headers={"X-OmniGrab-Pin": pin},
            timeout=3,
        )
        assert r_delta.status_code == 200
        assert [t["id"] for t in r_delta.json()["tasks"]] == ["new"]

        # Valid PIN + inside media_root streams file bytes
        r_media = requests.get(
            f"http://127.0.0.1:{srv.port}/api/media?path=sample.mp3",
            headers={"X-OmniGrab-Pin": pin},
            timeout=3,
        )
        assert r_media.status_code == 200 and r_media.content == b"ID3_SAMPLE_BYTES"

        # Traversal outside media_root blocked with 403
        r_trav = requests.get(
            f"http://127.0.0.1:{srv.port}/api/media?path=../outside.txt",
            headers={"X-OmniGrab-Pin": pin},
            timeout=3,
        )
        assert r_trav.status_code == 403

        # Wrong PIN rejected with 401
        r_bad = requests.get(f"http://127.0.0.1:{srv.port}/api/media?path=sample.mp3", timeout=3)
        assert r_bad.status_code == 401
        assert pin in url
    finally:
        srv.stop()
    assert Qt.AlignCenter is not None

def test_p9_lan_remote_pin_lockout_and_recovery(monkeypatch) -> None:
    monkeypatch.setattr(lan_remote, "PIN_MAX_FAILURES", 3)
    monkeypatch.setattr(lan_remote, "PIN_LOCK_BASE_SEC", 0.25)
    monkeypatch.setattr(lan_remote, "PIN_LOCK_MAX_SEC", 0.5)
    srv = LanRemoteServer(
        status_provider=lambda: {"running": 0, "queued": 0, "done": 0, "speed_text": "0 B/s", "paused": False},
        port=0,
        bind_host="127.0.0.1",
    )
    srv.start()
    try:
        sess = requests.Session()
        sess.trust_env = False
        base = f"http://127.0.0.1:{srv.port}"
        wrong = {"X-OmniGrab-Pin": "000000"}
        for _ in range(3):
            assert sess.get(f"{base}/api/status", headers=wrong, timeout=3).status_code == 401

        locked = sess.get(f"{base}/api/status", headers={"X-OmniGrab-Pin": srv.pin}, timeout=3)
        assert locked.status_code == 429
        assert locked.json() == {"ok": False, "error": "too_many_attempts"}
        assert int(locked.headers["Retry-After"]) >= 1

        time.sleep(0.35)  # first lock (0.25s) expired
        assert sess.get(f"{base}/api/status", headers=wrong, timeout=3).status_code == 401  # one more failure re-locks
        relocked = sess.get(f"{base}/api/status", headers={"X-OmniGrab-Pin": srv.pin}, timeout=3)
        assert relocked.status_code == 429

        time.sleep(0.6)  # second lock (0.5s, doubled) expired
        ok = sess.get(f"{base}/api/status", headers={"X-OmniGrab-Pin": srv.pin}, timeout=3)
        assert ok.status_code == 200 and ok.json()["ok"] is True
        # A successful PIN cleared the failure counter for this client.
        assert sess.get(f"{base}/api/status", headers=wrong, timeout=3).status_code == 401
    finally:
        srv.stop()


def test_p9_pin_attempt_limiter_exponential_backoff_and_cap() -> None:
    clock = [1000.0]
    limiter = PinAttemptLimiter(now=lambda: clock[0])
    for _ in range(4):
        assert limiter.record_failure("1.2.3.4") == 0.0
    assert limiter.record_failure("1.2.3.4") == 30.0
    assert limiter.retry_after("1.2.3.4") == 30.0
    clock[0] += 31.0
    assert limiter.retry_after("1.2.3.4") == 0.0

    # After the first lock, one more failure immediately doubles the next lock.
    durations = [limiter.record_failure("1.2.3.4")]
    for _ in range(5):
        clock[0] += durations[-1] + 1.0
        durations.append(limiter.record_failure("1.2.3.4"))
    assert durations[:6] == [60.0, 120.0, 240.0, 480.0, 600.0, 600.0]
    assert max(durations) == lan_remote.PIN_LOCK_MAX_SEC

    limiter.record_success("1.2.3.4")
    assert limiter.retry_after("1.2.3.4") == 0.0
    assert limiter.record_failure("1.2.3.4") == 0.0


def test_p9_lan_remote_mobile_page_csp_and_no_dynamic_innerhtml() -> None:
    payload = '<img src=x onerror=alert(1)>'
    srv = LanRemoteServer(
        search_provider=lambda kw: [{
            "platform": "ctfile",
            "platform_label": payload,
            "title": payload,
            "password": "<script>alert(1)</script>",
            "source_name": payload,
            "admit_line": "https://url84.ctfile.com/f/1-2-3",
        }],
        tasks_provider=lambda: [{
            "id": "t1",
            "status": "running",
            "title": payload,
            "platform_label": payload,
            "updated_at": 1.0,
        }],
        port=0,
        bind_host="127.0.0.1",
    )
    srv.start()
    try:
        resp = requests.get(f"http://127.0.0.1:{srv.port}/", timeout=3)
        assert resp.status_code == 200
        csp = resp.headers.get("Content-Security-Policy", "")
        assert "default-src 'none'" in csp
        assert "script-src 'unsafe-inline'" in csp
        assert resp.headers.get("X-Content-Type-Options") == "nosniff"
        html = resp.text
        assert payload not in html  # untrusted hits are never server-rendered
        for match in re.finditer(r"innerHTML\s*=\s*([^;]+);", html):
            assert "${" not in match.group(1), "innerHTML must never interpolate untrusted data"
        assert "tag.textContent" in html and "headTitle.textContent" in html
        assert "meta.textContent" in html and "titleText.textContent" in html
    finally:
        srv.stop()

