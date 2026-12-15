"""v1.1.5 S21 TDD suite: WCAG helper deduplication, Smart Share-Text Extraction & inline chip UX, Sniff quick filter pills."""
from __future__ import annotations

import ast
from pathlib import Path
import re

from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtGui import QColor, QGuiApplication, QPalette
from PySide6.QtWidgets import QApplication, QLabel, QMessageBox
import pytest

from cozone.core.media_discovery import MediaCandidate
from cozone.core.settings import Settings
from cozone.gui.studio import page_capture as PC
from cozone.gui.studio import page_sniff as PS
from cozone.gui.studio import share_picker_dialog as SP
from cozone.gui.studio import web_scrape_dialog as WS
from cozone.gui.studio.engine_host import StudioHost
from cozone.gui.studio.page_capture import CapturePage, extract_smart_paste_links, format_smart_paste_links
from cozone.gui.studio.page_sniff import SniffStudioPage
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme

REPO_ROOT = Path(__file__).resolve().parents[1]
OWNED_PROD_FILES = (
    "cozone/gui/studio/page_capture.py",
    "cozone/gui/studio/page_sniff.py",
    "cozone/gui/studio/web_scrape_dialog.py",
    "cozone/gui/studio/share_picker_dialog.py",
)


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush(rounds: int = 6) -> None:
    app = _app()
    for _ in range(rounds):
        app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        app.processEvents()


# ---------------------------------------------------------------------------
# 1. WCAG Helper Deduplication, Module Aliases & Safe Fallback
# ---------------------------------------------------------------------------


def test_wcag_helpers_deduplicated_across_sniff_scrape_share_with_aliases_and_fallback(monkeypatch) -> None:
    _app()
    aliases = ("_rel_luminance", "_contrast_ratio", "_ensure_wcag_fg", "_set_label_fg")
    for mod in (PS, WS, SP):
        for name in aliases:
            assert callable(getattr(mod, name, None)), f"{mod.__name__}.{name} must remain callable"
        if mod is not PS:
            for name in aliases:
                assert getattr(mod, name) is getattr(PS, name), (
                    f"{mod.__name__}.{name} should delegate directly to page_sniff.{name}"
                )

    # Confirm AST of web_scrape_dialog.py and share_picker_dialog.py contain no duplicate local defs
    for rel in ("cozone/gui/studio/web_scrape_dialog.py", "cozone/gui/studio/share_picker_dialog.py"):
        tree = ast.parse((REPO_ROOT / rel).read_text(encoding="utf-8"))
        local_defs = {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}
        assert not (local_defs & set(aliases)), f"{rel} still defines duplicate helpers: {local_defs & set(aliases)}"

    # Exercise fallback path (when theme module helpers are absent)
    monkeypatch.setattr(PS, "_theme_relative_luminance", None)
    monkeypatch.setattr(PS, "_theme_wcag_contrast_ratio", None)
    monkeypatch.setattr(PS, "_theme_ensure_wcag_contrast", None)

    assert PS._rel_luminance("#000000") == pytest.approx(0.0, abs=1e-6)
    assert PS._rel_luminance("#ffffff") == pytest.approx(1.0, abs=1e-6)
    assert PS._contrast_ratio("#ffffff", "#000000") == pytest.approx(21.0, abs=1e-3)

    for th in STUDIO_THEMES:
        studio_theme.apply(th)
        bg = studio_theme.token("bg")
        card = studio_theme.token("card")
        card2 = studio_theme.token("card2")
        fg_single = PS._ensure_wcag_fg(studio_theme.token("subtle"), bg)
        assert PS._contrast_ratio(fg_single, bg) >= 4.5
        fg_tuple = WS._ensure_wcag_fg(studio_theme.token("muted"), (card, card2))
        assert SP._contrast_ratio(fg_tuple, card) >= 4.5
        assert SP._contrast_ratio(fg_tuple, card2) >= 4.5

    # Exercise delegation path when theme canonical helpers exist
    calls: list[str] = []

    def _fake_lum(c):
        calls.append("lum")
        return 0.0 if QColor(c).name() == "#000000" else 1.0

    def _fake_ratio(a, b):
        calls.append("ratio")
        return 21.0

    def _fake_ensure(fg, bgs, *, min_ratio=4.5):
        calls.append("ensure")
        return "#ffffff"

    monkeypatch.setattr(PS, "_theme_relative_luminance", _fake_lum)
    monkeypatch.setattr(PS, "_theme_wcag_contrast_ratio", _fake_ratio)
    monkeypatch.setattr(PS, "_theme_ensure_wcag_contrast", _fake_ensure)

    assert PS._rel_luminance("#000000") == 0.0
    assert PS._contrast_ratio("#ffffff", "#000000") == 21.0
    assert PS._ensure_wcag_fg("#777777", ("#060608",)) == "#ffffff"
    assert {"lum", "ratio", "ensure"}.issubset(set(calls))

    # _set_label_fg applies palette roles and tolerates None
    PS._set_label_fg(None, "#ffffff")
    lbl = QLabel("contrast")
    try:
        WS._set_label_fg(lbl, "#123456")
        assert lbl.palette().color(QPalette.ColorRole.WindowText).name() == "#123456"
        assert lbl.palette().color(QPalette.ColorRole.Text).name() == "#123456"
    finally:
        lbl.deleteLater()
        _flush(2)


# ---------------------------------------------------------------------------
# 2. Smart Share-Text Extraction Helper (extract_smart_paste_links)
# ---------------------------------------------------------------------------


def test_extract_smart_paste_links_strips_social_noise_and_pairs_passcodes() -> None:
    # 1. Baidu Pan multi-line social copy with noise before & after
    baidu_chat = (
        "通过网盘分享的文件：4K纪录片合集.mkv\n"
        "复制这段话打开百度网盘手机App，操作更方便哦\n"
        "链接: https://pan.baidu.com/s/1AbCdEfGhIjK 提取码: abcd\n"
        "--来自百度网盘超级会员v5的分享"
    )
    assert extract_smart_paste_links(baidu_chat) == [
        ("https://pan.baidu.com/s/1AbCdEfGhIjK", "abcd"),
    ]

    # 2. Quark copy with ?pwd= query and glued Chinese suffix
    quark_chat = (
        "我用夸克网盘分享了「资料合集」，点击链接即可保存。\n"
        "链接：https://pan.quark.cn/s/9a8b7c6d5e4f?pwd=9k2m复制这段话打开夸克网盘App"
    )
    assert extract_smart_paste_links(quark_chat) == [
        ("https://pan.quark.cn/s/9a8b7c6d5e4f?pwd=9k2m", "9k2m"),
    ]

    # 3. Noise line sandwiched BETWEEN URL line and passcode line
    sandwiched = (
        "复制这段话打开网盘App\n"
        "https://pan.baidu.com/s/1XyZ98765432\n"
        "复制这段内容后打开手机App操作更方便哦\n"
        "提取码：ef56"
    )
    assert extract_smart_paste_links(sandwiched) == [
        ("https://pan.baidu.com/s/1XyZ98765432", "ef56"),
    ]

    # 4. Space-separated pwd=abcd after URL
    space_pwd = "快看这个资源 https://pan.xunlei.com/s/VN1234567890 pwd=q7w8 复制这段话打开迅雷App"
    assert extract_smart_paste_links(space_pwd) == [
        ("https://pan.xunlei.com/s/VN1234567890", "q7w8"),
    ]

    # 5. Multiple mixed links (netdisk + bilibili + magnet) with zero passcode cross-bleed
    mixed = (
        "复制这段话打开百度网盘：https://pan.baidu.com/s/1FirstShare01 提取码: aa11\n"
        "备用夸克：https://pan.quark.cn/s/SecondShare02?pwd=bb22\n"
        "视频原片：https://www.bilibili.com/video/BV1GJ411x7h7 复制这段话打开哔哩哔哩\n"
        "提取码: cc33 链接：https://pan.baidu.com/s/1ThirdShare03\n"
        "磁力：magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567"
    )
    assert extract_smart_paste_links(mixed) == [
        ("https://pan.baidu.com/s/1FirstShare01", "aa11"),
        ("https://pan.quark.cn/s/SecondShare02?pwd=bb22", "bb22"),
        ("https://www.bilibili.com/video/BV1GJ411x7h7", ""),
        ("https://pan.baidu.com/s/1ThirdShare03", "cc33"),
        ("magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567", ""),
    ]

    # 6. Two links on the SAME line with distinct passcodes
    same_line = "https://pan.baidu.com/s/1OneA 提取码: 1111  https://pan.quark.cn/s/TwoB 提取码: 2222"
    assert extract_smart_paste_links(same_line) == [
        ("https://pan.baidu.com/s/1OneA", "1111"),
        ("https://pan.quark.cn/s/TwoB", "2222"),
    ]

    # 7. Duplicate URL upgraded when second occurrence carries passcode
    dup = "https://pan.baidu.com/s/1Dup001\nhttps://pan.baidu.com/s/1Dup001 提取码: z9x8"
    assert extract_smart_paste_links(dup) == [
        ("https://pan.baidu.com/s/1Dup001", "z9x8"),
    ]

    # 8. Pure chat noise without any URL returns []
    assert extract_smart_paste_links("复制这段话打开百度网盘App，提取码: abcd") == []
    assert extract_smart_paste_links("") == []

    # 9. Clean formatting omits duplicate 提取码 suffix when ?pwd= already in query
    formatted = format_smart_paste_links([
        ("https://pan.baidu.com/s/1Abc", "1234"),
        ("https://pan.quark.cn/s/2Def?pwd=5678", "5678"),
    ])
    assert formatted == "https://pan.baidu.com/s/1Abc 提取码: 1234\nhttps://pan.quark.cn/s/2Def?pwd=5678"


# ---------------------------------------------------------------------------
# 3. CapturePage Non-Intrusive Inline Chip & Duplicate Clipboard Suppression
# ---------------------------------------------------------------------------


def test_capture_page_inline_chip_confirmation_and_no_duplicate_clipboard_popups(
    tmp_path: Path, monkeypatch
) -> None:
    app = _app()
    monkeypatch.setenv("OG_INTENT_PROBE", "0")
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    studio_theme.bootstrap(app, "obsidian")

    # Guard against any modal QMessageBox popup ever firing
    modal_calls: list[str] = []
    for meth in ("information", "question", "warning", "critical", "exec"):
        monkeypatch.setattr(QMessageBox, meth, lambda *a, m=meth, **k: modal_calls.append(m))

    s = Settings(out_dir=str(tmp_path / "dl"), auto_update_kernel=False, check_updates=False, watch_clipboard=False)
    host = StudioHost(s)
    page = CapturePage(host)
    cb = QGuiApplication.clipboard()
    try:
        page.resize(1120, 720)
        page.show()
        _flush()
        assert page.smart_paste_bar.isHidden()

        # Enable clipboard watch and simulate noisy social share copy
        page.clip_watch_cb.setChecked(True)
        noisy1 = "复制这段话打开百度网盘App 链接：https://pan.baidu.com/s/1ClipChip01 提取码: ab12"
        cb.setText(noisy1)
        page._on_clipboard_changed()
        _flush()

        assert not page.smart_paste_bar.isHidden()
        assert "1" in page.smart_paste_lbl.text()
        assert "提取码" in page.smart_paste_lbl.text()
        assert page._smart_paste_prompt_count == 1
        assert modal_calls == []

        # Duplicate clipboard trigger (same text OR different noise wrapping identical link+pwd) must NOT re-prompt
        page._on_clipboard_changed()
        noisy1_variant = "通过网盘分享的文件：电影\nhttps://pan.baidu.com/s/1ClipChip01\n提取码: ab12"
        cb.setText(noisy1_variant)
        page._on_clipboard_changed()
        _flush()
        assert page._smart_paste_prompt_count == 1
        assert modal_calls == []

        # Confirm via inline chip -> clean URL + passcode filled and pwd_edit hydrated
        page.smart_paste_apply_btn.click()
        _flush()
        assert page.smart_paste_bar.isHidden()
        assert "复制这段话" not in page.link_edit.toPlainText()
        assert "https://pan.baidu.com/s/1ClipChip01" in page.link_edit.toPlainText()
        assert "ab12" in page.link_edit.toPlainText()
        assert page.pwd_edit.text() == "ab12"

        # Dismissing a new clipboard link suppresses repeated prompting on duplicate clipboard events
        noisy2 = "复制这段话打开夸克网盘App https://pan.quark.cn/s/ClipChip02?pwd=cd34"
        cb.setText(noisy2)
        page._on_clipboard_changed()
        _flush()
        assert not page.smart_paste_bar.isHidden()
        assert page._smart_paste_prompt_count == 2

        page.smart_paste_dismiss_btn.click()
        _flush()
        assert page.smart_paste_bar.isHidden()

        # Re-emitting same link does not re-open chip bar
        page._on_clipboard_changed()
        cb.setText("我用夸克网盘分享了「片单」 https://pan.quark.cn/s/ClipChip02?pwd=cd34")
        page._on_clipboard_changed()
        _flush()
        assert page.smart_paste_bar.isHidden()
        assert page._smart_paste_prompt_count == 2

        # Explicit paste button with noisy share text cleans immediately & offers non-intrusive restore
        page.link_edit.clear()
        noisy3 = "复制这段话打开百度网盘App https://pan.baidu.com/s/1PasteBtn03 提取码: ef56"
        cb.setText(noisy3)
        page.paste_clipboard()
        _flush()
        assert "复制这段话" not in page.link_edit.toPlainText()
        assert "https://pan.baidu.com/s/1PasteBtn03" in page.link_edit.toPlainText()
        assert not page.smart_paste_bar.isHidden()
        assert not page.smart_paste_restore_btn.isHidden()

        page.smart_paste_restore_btn.click()
        _flush()
        assert "复制这段话" in page.link_edit.toPlainText()
        assert page.smart_paste_bar.isHidden()

        # Direct noisy text in link_edit surfaces opt-in cleanup chip without mutating input until confirmed
        direct_noisy = "复制这段话打开夸克网盘App https://pan.quark.cn/s/DirectNoisy04 提取码: gh78"
        page.link_edit.setPlainText(direct_noisy)
        page._refresh_analysis()
        _flush()
        assert page.link_edit.toPlainText() == direct_noisy
        assert not page.smart_paste_bar.isHidden()
        assert page.smart_paste_apply_btn.text() == "清理并填入"
        prev_prompts = page._smart_paste_prompt_count
        page._refresh_analysis()
        assert page._smart_paste_prompt_count == prev_prompts
        page.smart_paste_apply_btn.click()
        _flush()
        assert page.smart_paste_bar.isHidden()
        assert "复制这段话" not in page.link_edit.toPlainText()
        assert "https://pan.quark.cn/s/DirectNoisy04" in page.link_edit.toPlainText()
        assert page.pwd_edit.text() == "gh78"
        assert modal_calls == []
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        host.shutdown()
        _flush()


# ---------------------------------------------------------------------------
# 4. SniffStudioPage 1-Click Quick Filter Pills (仅选视频 / 仅选音频 / ≥10MB)
# ---------------------------------------------------------------------------


def test_sniff_page_quick_filter_pills_and_live_selection_feedback(tmp_path: Path, monkeypatch) -> None:
    app = _app()
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    studio_theme.bootstrap(app, "obsidian")
    s = Settings(out_dir=str(tmp_path / "dl"), auto_update_kernel=False, motion_mode="reduced")
    host = StudioHost(s)
    page = SniffStudioPage(host)
    try:
        page.resize(980, 640)
        page.show()
        page.ensure_initialized()
        _flush()

        assert page.btn_quick_video.text() == "仅选视频"
        assert page.btn_quick_audio.text() == "仅选音频"
        assert page.btn_quick_large.text() == "≥10MB"

        mb = 1024 * 1024
        cands = (
            MediaCandidate(url="https://cdn.example.test/v_4k.mp4", kind="video", title="4K 主片", height=2160, size_bytes=80 * mb),
            MediaCandidate(url="https://cdn.example.test/v_1080.mp4", kind="video", title="1080p 正片", height=1080, size_bytes=24 * mb),
            MediaCandidate(url="https://cdn.example.test/v_preview.mp4", kind="video", title="短视频预览", height=480, size_bytes=3 * mb),
            MediaCandidate(url="https://cdn.example.test/a_flac.flac", kind="audio", title="无损原声", size_bytes=16 * mb),
            MediaCandidate(url="https://cdn.example.test/a_mp3.mp3", kind="audio", title="普通音频", size_bytes=4 * mb),
            MediaCandidate(url="https://cdn.example.test/cover.jpg", kind="image", title="封面图", size_bytes=512 * 1024),
            MediaCandidate(url="https://cdn.example.test/live.m3u8", kind="hls", title="HLS 清单", height=1080, size_bytes=None),
        )
        model = page._embedded.model
        model.set_candidates(cands)
        page._embedded._refresh_results()
        _flush()

        assert len(model.visible) == 7
        assert page.selected_count_badge.text() == "已选 0"

        # 1. Click 仅选视频 -> filters to 3 videos AND selects all 3 with live counter feedback
        page.btn_quick_video.click()
        _flush()
        assert page.btn_quick_video.isChecked()
        assert not page.btn_quick_audio.isChecked()
        assert len(model.visible) == 3
        assert all(c.kind == "video" for c in model.visible)
        assert len(model.selected()) == 3
        assert page.selected_count_badge.text() == "已选 3"
        assert "已选 3 / 7" in page.selection_counter_lbl.text()

        # 2. Combine with ≥10MB -> narrows to 2 large videos (80MB + 24MB), auto-selected
        page.btn_quick_large.click()
        _flush()
        assert page.btn_quick_large.isChecked()
        assert len(model.visible) == 2
        assert all(c.kind == "video" and (c.size_bytes or 0) >= 10 * mb for c in model.visible)
        assert len(model.selected()) == 2
        assert page.selected_count_badge.text() == "已选 2"
        assert "已选 2 / 7" in page.selection_counter_lbl.text()
        assert "≥10MB" in page.selection_counter_lbl.text()

        # 3. Switch to 仅选音频 while ≥10MB stays active -> narrows to 1 large audio (16MB)
        page.btn_quick_audio.click()
        _flush()
        assert page.btn_quick_audio.isChecked()
        assert not page.btn_quick_video.isChecked()
        assert len(model.visible) == 1
        assert model.visible[0].url.endswith("a_flac.flac")
        assert len(model.selected()) == 1
        assert page.selected_count_badge.text() == "已选 1"
        assert "已选 1 / 7" in page.selection_counter_lbl.text()

        # 4. Toggle ≥10MB OFF while 仅选音频 stays active -> restores both audios (2 selected)
        page.btn_quick_large.click()
        _flush()
        assert not page.btn_quick_large.isChecked()
        assert len(model.visible) == 2
        assert all(c.kind == "audio" for c in model.visible)
        assert len(model.selected()) == 2
        assert page.selected_count_badge.text() == "已选 2"

        # 5. Toggle 仅选音频 OFF -> restores all 7 candidates, 0 selected
        page.btn_quick_audio.click()
        _flush()
        assert not page.btn_quick_audio.isChecked()
        assert len(model.visible) == 7
        assert len(model.selected()) == 0
        assert page.selected_count_badge.text() == "已选 0"

        # 6. Click ≥10MB standalone -> filters to 3 large items across video + audio (80MB, 24MB, 16MB)
        page.btn_quick_large.click()
        _flush()
        assert len(model.visible) == 3
        assert len(model.selected()) == 3
        assert page.selected_count_badge.text() == "已选 3"

        # 7. All 4 themes maintain WCAG >= 4.5:1
        for th in STUDIO_THEMES:
            studio_theme.apply(th, app=app)
            _flush(3)
            for label_name, fg_hex, bg_hex in page.theme_contrast_pairs():
                assert PS._contrast_ratio(fg_hex, bg_hex) >= 4.5, f"{th} {label_name}"
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        host.shutdown()
        _flush()


# ---------------------------------------------------------------------------
# 5. Static Hygiene: Zero #hex QSS/Literals, Tooltip <= 20, UTF-8 LF, No Top-Level WebEngine
# ---------------------------------------------------------------------------


def test_s21_owned_files_zero_hex_tooltip_limit_utf8_lf_and_no_top_level_webengine() -> None:
    hex_re = re.compile(r"#[0-9a-fA-F]{3,8}\b")
    for rel in OWNED_PROD_FILES:
        path = REPO_ROOT / rel
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"BOM forbidden in {rel}"
        assert b"\r" not in raw, f"CRLF forbidden in {rel}"
        text = raw.decode("utf-8")
        assert not hex_re.findall(text), f"Hardcoded hex literal found in {rel}: {hex_re.findall(text)}"

        tree = ast.parse(text, filename=rel)
        # No top-level QtWebEngine import
        for stmt in tree.body:
            if isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    assert "QtWebEngine" not in alias.name
            elif isinstance(stmt, ast.ImportFrom) and stmt.module:
                assert "QtWebEngine" not in stmt.module

        # Every static setToolTip literal <= 20 non-whitespace chars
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
