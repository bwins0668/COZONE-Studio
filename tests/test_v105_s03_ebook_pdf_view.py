"""v1.0.5 S03: PDF reader atomic anti-overwrite exports and four-theme live chrome styling."""
from __future__ import annotations

import ast
import errno
import hashlib
import os
from pathlib import Path
import re
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QPoint
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QApplication

from cozone.core.ebook_ast import BookDocument, BookMetadata, ChapterNode, ExportOptions
from cozone.core import ebook_pdf_exporter as pdf_exp
from cozone.gui.studio import ebook_pdf_view as pdf_view_mod
from cozone.gui.studio.ebook_pdf_view import EbookPdfView
from cozone.gui.studio.theme import STUDIO_THEMES, resolved_tokens, studio_theme

ROOT = Path(__file__).resolve().parents[1]
VIEW_SRC = ROOT / "cozone" / "gui" / "studio" / "ebook_pdf_view.py"
EXPORTER_SRC = ROOT / "cozone" / "core" / "ebook_pdf_exporter.py"

LEGACY_DARK_HEXES = (
    "#0b0b0e", "#16161b", "#a1a1aa", "#8e8e98", "#111115", "#24242b", "#1c1c22",
    "#131317", "#15151a", "#26262f", "#2a2a33", "#32323c", "#e4e4e7",
)


@pytest.fixture(scope="module")
def app(request):
    from tests.qt_helpers import qapp

    return qapp(request)


def _settle(rounds: int = 6) -> None:
    for _ in range(rounds):
        QApplication.processEvents()


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _sample_doc() -> BookDocument:
    body = "\n\n".join(
        f"第{i}段：航线校准记录与星图观测，确保每行文字可读且可被重排提取。" for i in range(1, 18)
    )
    return BookDocument(
        metadata=BookMetadata(title="矢量精读样书", authors=("沈栖",), book_id="s03_pdf_bk"),
        chapters=[
            ChapterNode(index=0, title="第一章 启航", content_text=body),
            ChapterNode(index=1, title="第二章 归航", content_text=body),
        ],
    )


@pytest.fixture(scope="module")
def seed_pdf(app, tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("s03_seed") / "seed.pdf"
    pdf_exp.export_pdf(_sample_doc(), out, options=ExportOptions(fmt="pdf", page_preset="A5", include_cover=False))
    assert out.read_bytes().startswith(b"%PDF-")
    return out


@pytest.fixture()
def source_pdf(seed_pdf: Path, tmp_path: Path) -> Path:
    src = tmp_path / "source.pdf"
    src.write_bytes(seed_pdf.read_bytes())
    return src


@pytest.fixture()
def view(app, source_pdf: Path):
    v = EbookPdfView()
    v.resize(1280, 800)
    assert v.open_pdf(source_pdf, title="矢量精读样书")
    _settle()
    yield v
    v.close_book()
    v.deleteLater()
    _settle(2)


def _owned_tmp_leftovers(folder: Path) -> list[str]:
    return sorted(p.name for p in folder.iterdir() if p.name.endswith(".tmp"))


# ---------------------------------------------------------------------------
# 1. Anti-overwrite protection of the open source PDF (path / hardlink / symlink)
# ---------------------------------------------------------------------------


def test_page_markdown_export_onto_open_source_pdf_is_renamed_and_source_untouched(view, source_pdf):
    before = _sha(source_pdf)
    out = view.export_current_page_md(source_pdf)
    assert out is not None
    assert out != source_pdf
    assert out.name == "source (2).pdf"
    assert _sha(source_pdf) == before
    assert out.read_text(encoding="utf-8").startswith("# 矢量精读样书")
    assert _owned_tmp_leftovers(source_pdf.parent) == []


def test_page_markdown_export_onto_hardlink_of_source_is_renamed(view, source_pdf):
    link = source_pdf.parent / "alias.md"
    try:
        os.link(source_pdf, link)
    except OSError as exc:  # pragma: no cover - filesystem without hardlinks
        pytest.skip(f"hardlinks unavailable: {exc}")
    before = _sha(source_pdf)
    ident = os.stat(source_pdf).st_ino
    out = view.export_current_page_md(link)
    assert out is not None and out.name == "alias (2).md"
    assert _sha(source_pdf) == before
    assert _sha(link) == before
    assert os.stat(link).st_ino == ident


def test_page_markdown_export_onto_symlink_of_source_is_renamed(view, source_pdf, monkeypatch):
    sym = source_pdf.parent / "sym.md"
    before = _sha(source_pdf)
    try:
        os.symlink(source_pdf, sym)
        real_symlink = True
    except (OSError, NotImplementedError):
        real_symlink = False

    if real_symlink:
        out = view.export_current_page_md(sym)
        assert out is not None and out.name == "sym (2).md"
        assert _sha(source_pdf) == before
        assert os.path.islink(sym)
        return

    # Deterministic fallback when Windows lacks symlink creation privilege: simulate realpath resolution.
    real_fn = pdf_exp.os.path.realpath

    def _fake_realpath(p):
        if os.path.normcase(os.path.abspath(os.fspath(p))) == os.path.normcase(os.path.abspath(os.fspath(sym))):
            return os.fspath(source_pdf)
        return real_fn(p)

    monkeypatch.setattr(pdf_exp.os.path, "realpath", _fake_realpath)
    out = view.export_current_page_md(sym)
    assert out is not None and out.name == "sym (2).md"
    assert _sha(source_pdf) == before
    assert out.read_text(encoding="utf-8").startswith("# 矢量精读样书")


def test_extra_protected_paths_and_reject_mode(tmp_path):
    keep = tmp_path / "keep.txt"
    keep.write_bytes(b"original-bytes")
    with pytest.raises(pdf_exp.ExportWriteError) as info:
        pdf_exp.atomic_write_export_bytes(
            b"new payload", keep, protected_paths=[keep], on_conflict="reject",
        )
    assert info.value.errno == errno.EEXIST
    assert keep.read_bytes() == b"original-bytes"
    assert _owned_tmp_leftovers(tmp_path) == []

    renamed = pdf_exp.atomic_write_export_bytes(b"new payload", keep, protected_paths=[keep])
    assert renamed.name == "keep (2).txt"
    assert renamed.read_bytes() == b"new payload"
    assert keep.read_bytes() == b"original-bytes"

    # Rename skips any already-existing unrelated sibling instead of clobbering it.
    third = pdf_exp.atomic_write_export_bytes(b"third", keep, protected_paths=[keep])
    assert third.name == "keep (3).txt"
    assert renamed.read_bytes() == b"new payload"


def test_unprotected_existing_target_is_atomically_replaced(view, tmp_path):
    target = tmp_path / "notes.md"
    target.write_text("stale", encoding="utf-8")
    out = view.export_current_page_md(target)
    assert out == target
    assert target.read_text(encoding="utf-8").startswith("# 矢量精读样书")
    assert _owned_tmp_leftovers(tmp_path) == []


def test_empty_or_invalid_payload_is_rejected_before_replace(tmp_path):
    target = tmp_path / "out.md"
    target.write_bytes(b"keep me")
    with pytest.raises(ValueError):
        pdf_exp.atomic_write_export_bytes(b"", target)
    with pytest.raises(ValueError):
        pdf_exp.atomic_write_export_bytes(b"\xff\xfe\x00bad", target, validator=pdf_exp.validate_utf8_text_file)
    with pytest.raises(ValueError):
        pdf_exp.atomic_write_export_bytes(b"not a pdf", tmp_path / "x.pdf", validator=pdf_exp.validate_pdf_file)
    assert target.read_bytes() == b"keep me"
    assert not (tmp_path / "x.pdf").exists()
    assert _owned_tmp_leftovers(tmp_path) == []


# ---------------------------------------------------------------------------
# 2. Simulated ENOSPC: only the owned temp file is removed, a clear error is reported
# ---------------------------------------------------------------------------


def _raise_enospc(*_a, **_k):
    raise OSError(errno.ENOSPC, "No space left on device")


def test_core_writer_enospc_cleans_only_owned_temp(tmp_path, monkeypatch):
    target = tmp_path / "book.txt"
    target.write_bytes(b"previous export")
    foreign = tmp_path / ".book.txt.foreign.tmp"
    foreign.write_bytes(b"not ours")
    monkeypatch.setattr(pdf_exp.os, "fsync", _raise_enospc)
    with pytest.raises(pdf_exp.ExportWriteError) as info:
        pdf_exp.atomic_write_export_bytes(b"fresh export body", target)
    assert info.value.errno == errno.ENOSPC
    assert "磁盘空间不足" in str(info.value)
    assert target.read_bytes() == b"previous export"
    assert foreign.read_bytes() == b"not ours"
    assert _owned_tmp_leftovers(tmp_path) == [foreign.name]


def test_view_page_export_enospc_reports_error_and_keeps_files(view, source_pdf, tmp_path, monkeypatch):
    target = tmp_path / "page.md"
    target.write_text("previous page", encoding="utf-8")
    before = _sha(source_pdf)
    monkeypatch.setattr(pdf_exp.os, "fsync", _raise_enospc)
    assert view.export_current_page_md(target) is None
    assert "磁盘空间不足" in view.reflow_status_lbl.text()
    assert "磁盘空间不足" in view.last_export_error
    assert target.read_text(encoding="utf-8") == "previous page"
    assert _sha(source_pdf) == before
    assert _owned_tmp_leftovers(tmp_path) == []


def test_pdf_exporter_enospc_and_hardlink_protection(app, seed_pdf, tmp_path, monkeypatch):
    src = tmp_path / "open.pdf"
    src.write_bytes(seed_pdf.read_bytes())
    before = _sha(src)
    link = tmp_path / "linked.pdf"
    try:
        os.link(src, link)
    except OSError as exc:  # pragma: no cover
        pytest.skip(f"hardlinks unavailable: {exc}")
    out = pdf_exp.export_pdf(
        _sample_doc(), link, options=ExportOptions(fmt="pdf", include_cover=False), protected_paths=[src],
    )
    assert out.name == "linked (2).pdf"
    assert out.read_bytes().startswith(b"%PDF-")
    assert _sha(src) == before and _sha(link) == before

    monkeypatch.setattr(pdf_exp.os, "fsync", _raise_enospc)
    with pytest.raises(pdf_exp.ExportWriteError, match="磁盘空间不足"):
        pdf_exp._atomic_write_verified_pdf(seed_pdf.read_bytes(), tmp_path / "full.pdf")
    assert not (tmp_path / "full.pdf").exists()
    assert _owned_tmp_leftovers(tmp_path) == []


def test_annotations_pdf_exporter_protects_source_and_handles_enospc(app, seed_pdf, tmp_path, monkeypatch):
    src = tmp_path / "notes_src.pdf"
    src.write_bytes(seed_pdf.read_bytes())
    before = _sha(src)
    out = pdf_exp.export_annotations_pdf(
        _sample_doc().metadata,
        [],
        src,
        protected_paths=[src],
    )
    assert out.name == "notes_src (2).pdf"
    assert out.read_bytes().startswith(b"%PDF-")
    assert _sha(src) == before

    monkeypatch.setattr(pdf_exp.os, "fsync", _raise_enospc)
    with pytest.raises(pdf_exp.ExportWriteError, match="磁盘空间不足"):
        pdf_exp.export_annotations_pdf(_sample_doc().metadata, [], tmp_path / "notes_fail.pdf")
    assert not (tmp_path / "notes_fail.pdf").exists()
    assert _owned_tmp_leftovers(tmp_path) == []


def test_whole_txt_fallback_writer_is_atomic_and_protects_source(view, source_pdf, monkeypatch):
    before = _sha(source_pdf)
    monkeypatch.setitem(sys.modules, "cozone.core.ebook_exporter", None)
    target = source_pdf.with_suffix(".txt")
    os.link(source_pdf, target)
    out = view.export_whole_txt(target)
    assert out is not None and out.name == "source (2).txt"
    text = out.read_text(encoding="utf-8")
    assert "《矢量精读样书》" in text
    assert _sha(source_pdf) == before
    assert _sha(target) == before
    assert _owned_tmp_leftovers(source_pdf.parent) == []


def test_whole_txt_main_path_never_overwrites_source(view, source_pdf):
    before = _sha(source_pdf)
    out = view.export_whole_txt(source_pdf)
    assert out is not None and Path(out) != source_pdf
    assert _sha(source_pdf) == before


def test_no_bare_write_text_or_write_bytes_in_export_modules():
    for path in (VIEW_SRC, EXPORTER_SRC):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        bad = [
            node.lineno
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"write_text", "write_bytes"}
        ]
        assert bad == [], f"{path.name}: bare write at lines {bad}"


# ---------------------------------------------------------------------------
# 3. Four-theme live styling, WCAG contrast, night-invert independence
# ---------------------------------------------------------------------------


def _relative_luminance(hex_color: str) -> float:
    c = QColor(hex_color)
    chans = []
    for v in (c.redF(), c.greenF(), c.blueF()):
        chans.append(v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4)
    return 0.2126 * chans[0] + 0.7152 * chans[1] + 0.0722 * chans[2]


def _contrast(fg: str, bg: str) -> float:
    a, b = sorted((_relative_luminance(fg), _relative_luminance(bg)), reverse=True)
    return (a + 0.05) / (b + 0.05)


def test_legacy_hardcoded_dark_chrome_hexes_removed():
    src = VIEW_SRC.read_text(encoding="utf-8").lower()
    found = [h for h in LEGACY_DARK_HEXES if h in src]
    assert found == []


@pytest.mark.parametrize("theme", STUDIO_THEMES)
def test_reader_palette_text_contrast_meets_wcag_aa(theme):
    pal = pdf_view_mod.pdf_reader_palette(theme)
    pairs = {
        "toolbar text": (pal["chrome_text"], pal["chrome_bg"]),
        "toolbar muted": (pal["chrome_muted"], pal["chrome_bg"]),
        "toc text": (pal["dock_text"], pal["dock_bg"]),
        "toc muted": (pal["dock_muted"], pal["dock_bg"]),
        "toc selected": (pal["sel_text"], pal["sel_bg"]),
        "search input": (pal["input_text"], pal["input_bg"]),
        "reflow text": (pal["reflow_text"], pal["reflow_bg"]),
        "reflow muted": (pal["reflow_muted"], pal["reflow_bg"]),
        "status bar": (pal["chrome_text"], pal["status_bg"]),
        "canvas hint": (pal["canvas_hint"], pal["canvas_bg"]),
    }
    for label, (fg, bg) in pairs.items():
        ratio = pdf_view_mod.contrast_ratio(fg, bg)
        assert ratio == pytest.approx(_contrast(fg, bg), rel=1e-6)
        assert ratio >= 4.5, f"{theme} {label}: {fg} on {bg} = {ratio:.2f}"


@pytest.mark.parametrize("theme", STUDIO_THEMES)
def test_apply_theme_restyles_every_chrome_surface(view, theme):
    view.apply_theme(theme)
    t = resolved_tokens(theme, studio_theme.accent_key)
    pal = pdf_view_mod.pdf_reader_palette(theme, studio_theme.accent_key)
    assert view.theme_key == theme
    qss = view.styleSheet().lower()
    for obj in ("ebookpdftoolbar", "ebookpdfleftdock", "ebookpdfbottombar", "ebookpdfsearch", "ebookpdfoutline",
                "ebookpdfthumbs", "ebookpdfpagelabel", "ebookpdftitle"):
        assert obj in qss, obj
    assert t["surface"].lower() in qss
    assert pal["chrome_text"].lower() in qss
    assert view.canvas.backdrop_color().name() == QColor(pal["canvas_bg"]).name()
    assert view.reflow_browser.styleSheet().lower().count(pal["reflow_bg"].lower()) >= 1


def test_theme_change_signal_drives_apply_theme(view, app):
    prev = studio_theme.preference
    try:
        studio_theme.apply("alabaster", app=app)
        _settle()
        assert view.theme_key == "alabaster"
        studio_theme.apply("obsidian", app=app)
        _settle()
        assert view.theme_key == "obsidian"
        # Legacy theme aliases gracefully normalize via resolve_studio_theme()
        studio_theme.apply("paper", app=app)
        _settle()
        assert view.theme_key == "alabaster"
        studio_theme.apply("midnight", app=app)
        _settle()
        assert view.theme_key == "obsidian"
    finally:
        studio_theme.apply(prev or "obsidian", app=app)
        _settle()


def test_night_invert_stays_independent_of_chrome_theme(view):
    view.set_dark_invert(True)
    view.apply_theme("alabaster")
    assert view.dark_invert is True and view.canvas.dark_invert is True
    assert view.btn_dark_invert.isChecked()
    pal = pdf_view_mod.pdf_reader_palette("alabaster", studio_theme.accent_key)
    assert view.canvas.backdrop_color().name() == QColor(pal["canvas_bg"]).name()
    view.apply_theme("obsidian")
    assert view.dark_invert is True
    view.set_dark_invert(False)
    view.apply_theme("alabaster")
    assert view.dark_invert is False and view.canvas.dark_invert is False


def _grab(view: EbookPdfView, theme: str, size: tuple[int, int], app) -> QImage:
    studio_theme.apply(theme, app=app)
    view.resize(*size)
    view.show()
    view.go_to_page(1)
    _settle(10)
    img = view.grab().toImage()
    assert not img.isNull() and img.width() >= size[0] - 2
    return img


def _close(a: QColor, b: QColor, tol: int = 10) -> bool:
    return abs(a.red() - b.red()) <= tol and abs(a.green() - b.green()) <= tol and abs(a.blue() - b.blue()) <= tol


def test_offscreen_screenshots_follow_theme_tokens(view, app, tmp_path):
    shots_dir = Path(os.environ.get("V105_S03_SHOTS") or tmp_path)
    shots_dir.mkdir(parents=True, exist_ok=True)
    prev = studio_theme.preference
    captured: dict[str, QImage] = {}
    try:
        for theme, size, name in (
            ("obsidian", (1280, 800), "S03_pdf_obsidian.png"),
            ("alabaster", (1280, 800), "S03_pdf_alabaster.png"),
            ("alabaster", (940, 620), "S03_pdf_alabaster_940x620.png"),
        ):
            img = _grab(view, theme, size, app)
            pal = pdf_view_mod.pdf_reader_palette(theme, studio_theme.accent_key)
            tb = view.toolbar_card
            tb_pt = tb.mapTo(view, QPoint(tb.width() - 4, 2))
            assert _close(img.pixelColor(tb_pt), QColor(pal["chrome_bg"])), (theme, img.pixelColor(tb_pt).name())
            bb = view.bottom_bar
            bb_pt = bb.mapTo(view, QPoint(4, bb.height() - 3))
            assert _close(img.pixelColor(bb_pt), QColor(pal["status_bg"])), theme
            cv = view.canvas.viewport()
            cv_pt = cv.mapTo(view, QPoint(3, 3))
            assert _close(img.pixelColor(cv_pt), QColor(pal["canvas_bg"])), theme
            assert view.title_lbl.width() > 20
            assert img.save(str(shots_dir / name))
            captured[theme] = img
    finally:
        studio_theme.apply(prev or "obsidian", app=app)
        _settle()

    preview = os.environ.get("V105_S03_PREVIEW")
    if preview:
        left = captured["obsidian"]
        right = _grab(view, "alabaster", (1280, 800), app)
        studio_theme.apply(prev or "obsidian", app=app)
        _settle()
        combo = QImage(left.width() + right.width() + 12, left.height(), QImage.Format.Format_RGB32)
        combo.fill(QColor("#202026"))
        p = QPainter(combo)
        p.drawImage(0, 0, left)
        p.drawImage(left.width() + 12, 0, right)
        p.end()
        Path(preview).parent.mkdir(parents=True, exist_ok=True)
        assert combo.save(preview)


def test_tooltips_and_search_field_contract_unchanged():
    src = VIEW_SRC.read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "setToolTip":
            arg = node.args[-1]
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                assert len(re.sub(r"\s+", "", arg.value)) <= 20
    assert 'self.search_edit.setAccessibleName("搜索 PDF 全文")' in src
    assert 'self.search_edit.setPlaceholderText("")' in src
