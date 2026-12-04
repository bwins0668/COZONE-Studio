"""Studio 9.0 security/dead-code regressions: token-free self-test output and OmniBar cleanup."""
from __future__ import annotations

from pathlib import Path
import runpy

from PySide6.QtWidgets import QApplication, QWidget

_ROOT = Path(__file__).resolve().parents[1]
_DY_ABOGUS = _ROOT / "cozone" / "engines" / "dy_abogus.py"


def test_dy_abogus_selftest_prints_no_token_material(capsys) -> None:
    source = _DY_ABOGUS.read_text(encoding="utf-8")
    main_block = source.split('if __name__ == "__main__":', 1)[1]
    assert "gen_mstoken()[:20]" not in main_block
    assert "..." not in main_block
    assert "len(ABogus().sign(" in main_block
    assert "len(gen_mstoken())" in main_block

    runpy.run_module("cozone.engines.dy_abogus", run_name="__main__")
    out = capsys.readouterr().out
    assert "sm3 ok;" in out
    assert "verify_fp ok;" in out
    assert "mstoken ok;" in out
    assert "..." not in out


class _StubSched:
    paused = False
    tasks: dict = {}

    def total_speed(self) -> float:
        return 0.0


class _StubHost:
    sched = _StubSched()

    def unread_notice_count(self) -> int:
        return 0


def test_omnibar_has_no_dead_utility_separator() -> None:
    app = QApplication.instance() or QApplication([])
    from cozone.gui.studio.omnibar import OmniBar

    bar = OmniBar(_StubHost())
    try:
        assert not hasattr(bar, "_util_sep")
        assert "omniUtilSep" not in {widget.objectName() for widget in bar.findChildren(QWidget)}
    finally:
        bar.deleteLater()
    assert app is not None
