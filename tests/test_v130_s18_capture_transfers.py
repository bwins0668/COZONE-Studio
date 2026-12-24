"""v1.3.0 S18 suite: Capture mixed-text batch URL parser, Transfers expired-CDN .part resume, and zero bare except-pass."""
from __future__ import annotations

import ast
import hashlib
import io
import json
from pathlib import Path
import re

import pytest
from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QColor, QDesktopServices, QImage, QPainter
from PySide6.QtWidgets import QApplication, QLabel, QPushButton, QStyle, QStyleOptionViewItem

from cozone.core import settings as settings_mod
from cozone.core.models import TaskOptions, TaskSpec
from cozone.core.settings import Settings, tasks_file
from cozone.core.task_state import DONE, FAILED, PAUSED, QUEUED, RUNNING, TaskState
from cozone.gui.studio import page_capture as PC
from cozone.gui.studio import page_transfers as PT
from cozone.gui.studio import transfers_model as TM
from cozone.gui.studio.page_capture import (
    BatchUrlPreview,
    ParsedBatchUrl,
    parse_mixed_batch_urls,
    summarize_mixed_batch_urls,
)
from cozone.gui.studio.theme import STUDIO_THEMES, TOKENS, studio_theme, wcag_contrast_ratio
from cozone.gui.studio.transfers_model import (
    inspect_task_part_resume,
    is_expired_cdn_signature_task,
    parse_content_range,
    resume_part_with_verified_range,
    verify_content_range_for_append,
)
from cozone.gui.studio.window import StudioWindow
from tests import qt_helpers

qt_helpers.silence_message_boxes(PT)

REPO_ROOT = Path(__file__).resolve().parents[1]
OWNED_PROD_FILES = (
    "cozone/gui/studio/page_capture.py",
    "cozone/gui/studio/page_transfers.py",
    "cozone/gui/studio/transfers_model.py",
)


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def _flush(app_inst: QApplication, ticks: int = 6) -> None:
    for _ in range(ticks):
        app_inst.processEvents()


def _make_win(app_inst: QApplication, tmp_path: Path, *, theme: str = "obsidian") -> StudioWindow:
    out = tmp_path / f"downloads_{theme}"
    out.mkdir(parents=True, exist_ok=True)
    tf = tasks_file()
    if tf.exists():
        tf.unlink(missing_ok=True)
    s = Settings.load()
    s.out_dir = str(out)
    s.theme = theme
    s.studio_accent = "cobalt"
    s.check_updates = False
    s.auto_update_kernel = False
    s.watch_clipboard = False
    s.minimize_to_tray = False
    s.restore_tasks = False
    w = StudioWindow(s)
    if w.page_cinema is not None:
        w.page_cinema._init_load_timer.stop()
    w.resize(1260, 830)
    w.show()
    _flush(app_inst, 8)
    return w


def _close_win(app_inst: QApplication, w: StudioWindow) -> None:
    w.shutdown()
    w.close()
    w.deleteLater()
    _flush(app_inst, 8)
    qt_helpers.flush_deferred_deletes()


class _FakeHttpResponse:
    def __init__(self, status_code: int, body: bytes, headers: dict[str, str], *, on_chunk=None):
        self.status_code = status_code
        self._body = body
        self.headers = dict(headers)
        self._on_chunk = on_chunk
        self.closed = False

    def iter_content(self, chunk_size: int = 65536):
        buf = io.BytesIO(self._body)
        while True:
            chunk = buf.read(chunk_size)
            if not chunk:
                break
            if callable(self._on_chunk):
                self._on_chunk(chunk)
            yield chunk

    def close(self) -> None:
        self.closed = True


# ==============================================================================
# 1. Static Hygiene: Zero bare except-pass in page_transfers & transfers_model,
#    Zero hardcoded #RRGGBB hex, UTF-8 LF, Tooltip <= 20 chars
# ==============================================================================


def test_page_transfers_and_model_have_zero_bare_except_pass() -> None:
    for rel in ("cozone/gui/studio/page_transfers.py", "cozone/gui/studio/transfers_model.py"):
        src = (REPO_ROOT / rel).read_text(encoding="utf-8")
        tree = ast.parse(src, filename=rel)
        bad: list[int] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler):
                is_bare_or_exc = node.type is None or (
                    isinstance(node.type, ast.Name) and node.type.id == "Exception"
                )
                is_pass = len(node.body) == 1 and isinstance(node.body[0], ast.Pass)
                if is_bare_or_exc and is_pass:
                    bad.append(node.lineno)
        assert bad == [], f"Bare except Exception: pass found in {rel} at lines {bad}"


def test_s18_owned_files_zero_hex_utf8_lf_and_tooltip_limit() -> None:
    hex_re = re.compile(r"#[0-9a-fA-F]{3,8}\b")
    for rel in OWNED_PROD_FILES:
        raw = (REPO_ROOT / rel).read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"BOM forbidden in {rel}"
        assert b"\r" not in raw, f"CRLF forbidden in {rel}"
        text = raw.decode("utf-8")
        assert not hex_re.findall(text), f"Hardcoded hex literal found in {rel}: {hex_re.findall(text)}"

        tree = ast.parse(text, filename=rel)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "setToolTip"
                and node.args
                and isinstance(node.args[-1], ast.Constant)
                and isinstance(node.args[-1].value, str)
            ):
                compact = re.sub(r"\s+", "", node.args[-1].value)
                assert len(compact) <= 20, f"{rel}:L{node.lineno} tooltip > 20 chars: {node.args[-1].value!r}"


# ==============================================================================
# 2. Capture Mixed-Text Batch URL Parser (parse_mixed_batch_urls)
# ==============================================================================


def test_parse_mixed_batch_urls_extracts_http_https_magnet_pairs_codes_and_deduplicates() -> None:
    hash_a = "0123456789abcdef0123456789abcdef01234567"
    mixed_prose = (
        "群友整理资料，大家自取：\n"
        "1. 通过网盘分享的文件：纪录片合集.mkv\n"
        "复制这段话打开百度网盘手机App，操作更方便哦\n"
        "链接：https://pan.baidu.com/s/1AlphaShare01 提取码: ab12\n"
        "2. 备用夸克（带查询参数）：https://pan.quark.cn/s/BravoShare02?pwd=cd34。\n"
        "3. 迅雷盘分卷：\n"
        "https://pan.xunlei.com/s/VNCharlie03\n"
        "pwd=ef56\n"
        "4. B站原片：https://www.bilibili.com/video/BV1GJ411x7h7\n"
        "提取码: gh78\n"
        "https://pan.baidu.com/s/1DeltaShare04\n"
        "5. 公开直链 [点击下载](http://cdn.example.org:80/files/demo_(1).mp4)\n"
        f"6. 磁力备份：magnet:?xt=urn:btih:{hash_a.upper()}\n"
        # Duplicates in different casing / query / dn forms:
        "重复的百度：HTTPS://PAN.BAIDU.COM/s/1AlphaShare01/\n"
        "重复的直链：http://cdn.example.org/files/demo_(1).mp4\n"
        f"更完整的磁力：magnet:?xt=urn:btih:{hash_a}&dn=Documentary4K\n"
        # Invalid / disallowed schemes & bare commit SHA must be ignored:
        "无效FTP：ftp://files.example.org/skip.zip\n"
        "本地路径：file:///C:/Windows/win.ini\n"
        "电驴：ed2k://|file|movie.mkv|1024|0123456789ABCDEF0123456789ABCDEF|/\n"
        "脚本：javascript:alert(1)\n"
        "坏磁力：magnet:?dn=missing_infohash\n"
        "提交哈希 commit 89abcdef0123456789abcdef0123456789abcdef 不算磁力\n"
    )

    items = parse_mixed_batch_urls(mixed_prose)
    assert all(isinstance(it, ParsedBatchUrl) for it in items)
    assert len(items) == 7

    assert items[0] == ("https://pan.baidu.com/s/1AlphaShare01", "ab12")
    assert "pwd=ab12" in items[0].resolved_url
    assert items[0].to_paste_line() == "https://pan.baidu.com/s/1AlphaShare01 提取码: ab12"

    assert items[1] == ("https://pan.quark.cn/s/BravoShare02?pwd=cd34", "cd34")
    assert items[1].to_paste_line() == "https://pan.quark.cn/s/BravoShare02?pwd=cd34"

    assert items[2] == ("https://pan.xunlei.com/s/VNCharlie03", "ef56")

    # Bilibili video must NOT steal the extraction code intended for DeltaShare04!
    assert items[3] == ("https://www.bilibili.com/video/BV1GJ411x7h7", "")
    assert items[4] == ("https://pan.baidu.com/s/1DeltaShare04", "gh78")

    # Balanced parentheses inside URL preserved; markdown wrapper stripped; duplicate :80 deduplicated
    assert items[5] == ("http://cdn.example.org:80/files/demo_(1).mp4", "")
    # Duplicate magnet merged and upgraded to keep dn=Documentary4K
    assert items[6].url.startswith("magnet:?")
    assert "dn=Documentary4K" in items[6].url
    assert items[6].access_code == ""

    # Summary metadata accurately captures raw, unique, duplicate, code, http, and magnet counts
    preview = summarize_mixed_batch_urls(mixed_prose)
    assert isinstance(preview, BatchUrlPreview)
    assert preview.unique_count == 7
    assert preview.duplicate_count == 3
    assert preview.raw_count == 10
    assert preview.paired_code_count == 4
    assert preview.http_count == 6
    assert preview.magnet_count == 1
    assert "待入队 7 条" in preview.badge_text
    assert "4 码" in preview.badge_text
    assert "去重 3" in preview.badge_text


def test_parse_mixed_batch_urls_upgrades_duplicate_with_code_and_handles_adjacent_same_line() -> None:
    text = (
        "https://pan.baidu.com/s/1BareFirst01\n"
        "https://pan.baidu.com/s/1BareFirst01 提取码: k9m2\n"
        "合集A https://pan.baidu.com/s/1SameLineA 提取码: 1122  合集B https://pan.quark.cn/s/SameLineB pwd=3344\n"
        "前有码 https://pan.baidu.com/s/1PrevCodeA 提取码: 5566\n"
        "提取码: 7788\n"
        "https://pan.baidu.com/s/1NextCodeB\n"
    )
    items = parse_mixed_batch_urls(text)
    assert items == [
        ("https://pan.baidu.com/s/1BareFirst01", "k9m2"),
        ("https://pan.baidu.com/s/1SameLineA", "1122"),
        ("https://pan.quark.cn/s/SameLineB", "3344"),
        ("https://pan.baidu.com/s/1PrevCodeA", "5566"),
        ("https://pan.baidu.com/s/1NextCodeB", "7788"),
    ]
    assert parse_mixed_batch_urls("") == []
    assert parse_mixed_batch_urls("纯中文聊天，没有任何有效网址，提取码: ab12") == []


def test_capture_page_surfaces_crisp_batch_preview_count_before_enqueueing(
    app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings_mod, "app_dir", lambda: tmp_path / "app_cfg")
    monkeypatch.setenv("OG_INTENT_PROBE", "0")

    w = _make_win(app, tmp_path, theme="obsidian")
    try:
        w.switch_page("capture")
        page = w.page_capture
        assert page.batch_preview_badge.isHidden()
        assert page.line_count_badge.text() == "0 行"

        pasted = (
            "资源汇总如下：\n"
            "链接1：https://pan.baidu.com/s/1PreviewAlpha01 提取码: ab12\n"
            "链接2：https://pan.quark.cn/s/PreviewBravo02 pwd=cd34\n"
            "链接3：https://pan.baidu.com/s/1PreviewAlpha01\n"
            "磁力：magnet:?xt=urn:btih:abcdef0123456789abcdef0123456789abcdef01&dn=SamplePack\n"
        )
        page.link_edit.setPlainText(pasted)
        _flush(app, 6)

        # Preview count appears immediately BEFORE clicking Start / enqueueing
        assert not page.batch_preview_badge.isHidden()
        assert "待入队 3 条" in page.batch_preview_badge.text()
        assert "2 码" in page.batch_preview_badge.text()
        assert "去重 1" in page.batch_preview_badge.text()
        assert "3 链接" in page.line_count_badge.text()
        assert not w.host.sched.tasks  # nothing enqueued yet

        snap = page.batch_preview()
        assert (snap.unique_count, snap.duplicate_count, snap.paired_code_count) == (3, 1, 2)

        # Theme switch preserves >= 4.5:1 contrast on CapturePage tokens in obsidian & alabaster
        for th in STUDIO_THEMES:
            studio_theme.apply(th, app=app)
            _flush(app, 4)
            t = TOKENS[th]
            for fg_k, bg_k in (("ok", "ok_bg"), ("accent", "accent_bg"), ("muted", "card2"), ("text", "card")):
                assert wcag_contrast_ratio(t[fg_k], t[bg_k]) >= 4.5

        # Clearing resets preview badge cleanly
        page.link_edit.clear()
        _flush(app, 4)
        assert page.batch_preview_badge.isHidden()
        assert page.line_count_badge.text() == "0 行"
    finally:
        _close_win(app, w)


# ==============================================================================
# 3. Expired-CDN (HTTP 403/410) Content-Range Verification & .part Resume
# ==============================================================================


def test_parse_and_verify_content_range_strict_byte_offset_rules() -> None:
    cr = parse_content_range("bytes 4096-8191/16384")
    assert cr is not None and (cr.start, cr.end, cr.total, cr.span_length, cr.unsatisfied) == (4096, 8191, 16384, 4096, False)

    cr_unsat = parse_content_range("bytes */16384")
    assert cr_unsat is not None and cr_unsat.unsatisfied and cr_unsat.total == 16384

    for bad_hdr in ("", "items 0-10/20", "bytes 100-50/200", "bytes 0-200/200", "bytes -1-10/20", "bytes */*"):
        assert parse_content_range(bad_hdr) is None

    # Exact offset match -> append approved
    v_ok = verify_content_range_for_append(206, "bytes 4096-16383/16384", 4096, expected_total=16384, content_length=12288)
    assert v_ok.ok and v_ok.action == "append" and v_ok.verified_offset == 4096 and v_ok.total_bytes == 16384

    # Offset mismatch -> rejected
    v_off = verify_content_range_for_append(206, "bytes 0-16383/16384", 4096, expected_total=16384)
    assert not v_off.ok and v_off.action == "reject"

    # Missing Content-Range on 206 with existing .part -> rejected
    v_miss = verify_content_range_for_append(206, None, 4096, expected_total=16384)
    assert not v_miss.ok and v_miss.action == "reject"

    # Total size changed -> rejected
    v_tot = verify_content_range_for_append(206, "bytes 4096-9999/10000", 4096, expected_total=16384)
    assert not v_tot.ok and v_tot.action == "reject"

    # Content-Length mismatch vs span -> rejected
    v_cl = verify_content_range_for_append(206, "bytes 4096-8191/16384", 4096, expected_total=16384, content_length=2048)
    assert not v_cl.ok and v_cl.action == "reject"

    # HTTP 200 when .part has bytes -> restart_required (never append full body!)
    v_200 = verify_content_range_for_append(200, None, 4096, expected_total=16384, content_length=16384)
    assert not v_200.ok and v_200.action == "restart_required"

    # HTTP 403 & 410 -> refresh_url
    for code in (403, 410):
        v_exp = verify_content_range_for_append(code, None, 4096, expected_total=16384)
        assert not v_exp.ok and v_exp.action == "refresh_url"

    # HTTP 416 matching exact completed size -> already_complete; mismatch -> reject
    v_416_ok = verify_content_range_for_append(416, "bytes */16384", 16384, expected_total=16384)
    assert v_416_ok.ok and v_416_ok.action == "already_complete"
    v_416_bad = verify_content_range_for_append(416, "bytes */16384", 4096, expected_total=16384)
    assert not v_416_bad.ok and v_416_bad.action == "reject"


def test_expired_cdn_403_410_part_resume_verifies_offset_and_never_overwrites_complete_files(
    app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings_mod, "app_dir", lambda: tmp_path / "app_cfg")
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda _u: True)

    full_payload = b"".join(hashlib.sha256(f"chunk-{i}".encode("ascii")).digest() for i in range(4096))  # 128 KiB
    have_bytes = 48 * 1024  # 48 KiB already downloaded before CDN signature expired

    w = _make_win(app, tmp_path, theme="obsidian")
    try:
        w.switch_page("transfers")
        page = w.page_transfers
        sched = w.host.sched
        sched.pause_all()

        media_dir = Path(w.host.s.out_dir) / "sites" / "media"
        media_dir.mkdir(parents=True, exist_ok=True)
        target_path = media_dir / "master_4k.mp4"
        part_path = media_dir / "master_4k.mp4.part"
        side_path = media_dir / "master_4k.mp4.part.json"
        part_path.write_bytes(full_payload[:have_bytes])
        side_path.write_text(
            json.dumps({"total": len(full_payload), "host": "old-cdn.example.com", "etag": '"old"'}),
            encoding="utf-8",
        )

        expired_url = "https://old-cdn.example.com/v1/master_4k.mp4?sig=expired410"
        fresh_url = "https://fresh-cdn.example.net/v2/master_4k.mp4?sig=fresh2026"
        st = TaskState(
            TaskSpec(
                id="t_exp_410",
                platform="sites",
                kind="single",
                url=expired_url,
                out_dir=str(w.host.s.out_dir),
                options=TaskOptions(
                    media={
                        "version": 1,
                        "selected": True,
                        "browser_takeover": {"url": expired_url, "filename": "master_4k.mp4"},
                    }
                ),
            ),
            status=FAILED,
            folder=str(media_dir),
            cur_name="master_4k.mp4",
            cur_done=have_bytes,
            cur_total=len(full_payload),
            bytes_done=have_bytes,
            fail=1,
            total=1,
            message="HTTP 410 Gone: CDN 直链签名已过期",
        )
        sched.tasks = {st.id: st}
        sched._index_task_locked(st.id, st)
        page.refresh()
        page.open_inspector(st)
        _flush(app, 6)

        assert is_expired_cdn_signature_task(st) is True
        assert TM._primary_action_info(st) == ("rebind_url", "刷新续传")
        snap = inspect_task_part_resume(st)
        assert snap.part_exists and snap.part_bytes == have_bytes and snap.expected_total == len(full_payload)
        assert not snap.complete_file_exists and snap.can_resume_part

        # Diagnostic banner & inspector (drawer at 1260px and split pane at wide width) surface retained .part bytes
        assert "48" in page._diag_lbl.text() or "KB" in page._diag_lbl.text()
        part_lbl = w.findChild(QLabel, "transfersPartStatusLbl")
        assert part_lbl is not None and ".part" in part_lbl.text()
        w.resize(1460, 860)
        _flush(app, 4)
        page.open_inspector(st)
        _flush(app, 4)
        split_part_lbl = page.split_inspector.findChild(QLabel, "transfersPartStatusLbl")
        assert split_part_lbl is not None and ".part" in split_part_lbl.text()

        # 1) Another HTTP 403/410 on refresh preserves .part untouched
        out_403 = page.verify_and_resume_expired_part(
            st.id,
            fresh_url,
            fetcher=lambda _u, _h: _FakeHttpResponse(403, b"expired", {}),
        )
        assert not out_403.ok and out_403.status == "expired_signature"
        assert part_path.read_bytes() == full_payload[:have_bytes]
        assert not target_path.exists()

        # 2) Mismatched Content-Range start offset -> rejected, .part untouched (0 bytes appended)
        out_bad_off = page.verify_and_resume_expired_part(
            st.id,
            fresh_url,
            fetcher=lambda _u, _h: _FakeHttpResponse(
                206,
                full_payload[1024:],
                {"Content-Range": f"bytes 1024-{len(full_payload) - 1}/{len(full_payload)}"},
            ),
        )
        assert not out_bad_off.ok and out_bad_off.status == "range_mismatch" and out_bad_off.appended_bytes == 0
        assert part_path.read_bytes() == full_payload[:have_bytes]

        # 3) HTTP 200 ignoring Range -> rejected, .part untouched
        out_200 = page.verify_and_resume_expired_part(
            st.id,
            fresh_url,
            fetcher=lambda _u, _h: _FakeHttpResponse(
                200,
                full_payload,
                {"Content-Length": str(len(full_payload))},
            ),
        )
        assert not out_200.ok and out_200.status == "restart_required" and out_200.appended_bytes == 0
        assert part_path.read_bytes() == full_payload[:have_bytes]

        # 4) Rebind preflight range verification rejects mismatched offset and keeps old URL
        assert (
            page.rebind_task_source_url(
                st.id,
                fresh_url,
                verify_range=True,
                fetcher=lambda _u, _h: _FakeHttpResponse(
                    206, b"x", {"Content-Range": f"bytes 0-0/{len(full_payload)}"}
                ),
            )
            is False
        )
        assert st.spec.url == expired_url
        assert part_path.read_bytes() == full_payload[:have_bytes]

        # 5) Existing complete file protection: NEVER silently overwrite!
        existing_complete_bytes = b"EXISTING-COMPLETE-USER-FILE-DO-NOT-OVERWRITE"
        target_path.write_bytes(existing_complete_bytes)
        assert page.rebind_task_source_url(st.id, fresh_url) is False
        with pytest.raises(FileExistsError):
            page.rebind_task_source_url(st.id, fresh_url, raise_on_error=True)

        out_exists = page.verify_and_resume_expired_part(
            st.id,
            fresh_url,
            fetcher=lambda _u, _h: pytest.fail("must not fetch when complete file already exists"),
        )
        assert not out_exists.ok and out_exists.status == "complete_file_exists"
        assert target_path.read_bytes() == existing_complete_bytes
        assert part_path.read_bytes() == full_payload[:have_bytes]

        # Remove complete file to test concurrent publish collision guard during streaming
        target_path.unlink()

        def _race_create_complete(_chunk: bytes) -> None:
            if not target_path.exists():
                target_path.write_bytes(existing_complete_bytes)

        out_race = resume_part_with_verified_range(
            fresh_url,
            target_path,
            expected_total=len(full_payload),
            fetcher=lambda _u, _h: _FakeHttpResponse(
                206,
                full_payload[have_bytes:],
                {
                    "Content-Range": f"bytes {have_bytes}-{len(full_payload) - 1}/{len(full_payload)}",
                    "Content-Length": str(len(full_payload) - have_bytes),
                },
                on_chunk=_race_create_complete,
            ),
        )
        assert not out_race.ok and out_race.status == "complete_file_exists"
        assert target_path.read_bytes() == existing_complete_bytes
        assert part_path.is_file() and part_path.stat().st_size == len(full_payload)

        # Reset .part back to partial 48 KiB and run happy-path verified Range resume
        target_path.unlink()
        part_path.write_bytes(full_payload[:have_bytes])
        seen_ranges: list[str] = []

        def _good_fetcher(req_url: str, req_headers: dict[str, str]):
            assert req_url == fresh_url
            rng = req_headers.get("Range", "")
            seen_ranges.append(rng)
            assert rng == f"bytes={have_bytes}-"
            tail = full_payload[have_bytes:]
            return _FakeHttpResponse(
                206,
                tail,
                {
                    "Content-Range": f"bytes {have_bytes}-{len(full_payload) - 1}/{len(full_payload)}",
                    "Content-Length": str(len(tail)),
                },
            )

        out_ok = page.verify_and_resume_expired_part(st.id, fresh_url, fetcher=_good_fetcher)
        assert out_ok.ok and out_ok.status == "completed"
        assert out_ok.part_bytes_before == have_bytes
        assert out_ok.appended_bytes == len(full_payload) - have_bytes
        assert out_ok.part_bytes_after == len(full_payload)
        assert seen_ranges == [f"bytes={have_bytes}-"]
        assert target_path.is_file()
        assert not part_path.exists()
        assert not side_path.exists()
        assert hashlib.sha256(target_path.read_bytes()).hexdigest() == hashlib.sha256(full_payload).hexdigest()
        assert st.status == DONE
        assert st.spec.url == fresh_url
    finally:
        _close_win(app, w)


def test_transfers_and_delegate_contrast_in_obsidian_and_alabaster(
    app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings_mod, "app_dir", lambda: tmp_path / "app_cfg")
    w = _make_win(app, tmp_path, theme="obsidian")
    try:
        w.switch_page("transfers")
        page = w.page_transfers
        media_dir = Path(w.host.s.out_dir) / "sites" / "media"
        media_dir.mkdir(parents=True, exist_ok=True)
        (media_dir / "clip_403.mp4.part").write_bytes(b"a" * 32768)

        t_exp = TaskState(
            TaskSpec(
                id="t_c_403",
                platform="sites",
                kind="single",
                url="https://cdn.example.com/clip_403.mp4?sig=old",
                out_dir=str(w.host.s.out_dir),
            ),
            status=FAILED,
            folder=str(media_dir),
            cur_name="clip_403.mp4",
            cur_done=32768,
            cur_total=131072,
            message="HTTP 403 Forbidden: signature expired",
        )
        w.host.sched.tasks = {t_exp.id: t_exp}
        page.refresh()

        for th in STUDIO_THEMES:
            studio_theme.apply(th, app=app)
            _flush(app, 6)
            for role, fg_hex, bg_hex in page.theme_contrast_pairs():
                assert wcag_contrast_ratio(fg_hex, bg_hex) >= 4.5, f"{th} {role}"
            # Exercise both base StudioTaskDelegate and themed delegate offscreen paint
            canvas = QImage(960, 88, QImage.Format_ARGB32_Premultiplied)
            opt = QStyleOptionViewItem()
            opt.rect = QRect(0, 0, 960, 84)
            opt.font = page.list_view.font()
            opt.state = QStyle.State_Enabled | QStyle.State_MouseOver
            idx = page.model.index(0, 0)
            for deleg in (page.delegate, TM.StudioTaskDelegate(page.list_view)):
                canvas.fill(QColor(studio_theme.token("bg")))
                p = QPainter(canvas)
                deleg.paint(p, opt, idx)
                p.end()
    finally:
        _close_win(app, w)
