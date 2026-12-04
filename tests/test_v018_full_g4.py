"""Full-suite GUI regressions: real layout metrics, both themes and a constrained screen."""
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from cozone.core import torrent_meta as TM
from cozone.gui import maintenance_dialog as MD
from cozone.gui import theme
from tests import qt_helpers
from tests.test_gui_v014_input import make_settings


@pytest.mark.parametrize("theme_name", ["light", "dark"])
@pytest.mark.parametrize("capped", [False, True])
def test_cleanup_measures_content_and_preserves_small_screen_scroll(
    request, fresh_appdata, og_tmp, monkeypatch, theme_name, capped,
):
    qt_helpers.qapp(request)
    theme.apply(theme_name)
    settings = make_settings(og_tmp)
    for digit in "1234":
        folder = Path(settings.bt_root()) / TM.INCOMPLETE_DIR / (digit * 16)
        folder.mkdir(parents=True)
        (folder / "partial.bin").write_bytes(b"x")
    monkeypatch.setattr(MD.MaintenanceDialog, "_fit_height",
                        lambda self, want: min(int(want), 560) if capped else int(want))
    dialog = MD.MaintenanceDialog(settings)
    try:
        dialog.show()
        assert dialog.wait_idle(10)
        assert dialog.bt_table.rowCount() == 4
        dialog.tabs.setCurrentIndex(1)
        # Qt posts layout updates after the measured resize and after hiding its scroll bar.
        for _ in range(4):
            QApplication.processEvents()
        scroll = dialog.clean_scroll
        if capped:
            assert dialog.height() == 560
            assert scroll.widget().sizeHint().height() > scroll.viewport().height()
            assert scroll.verticalScrollBar().isVisible()
        else:
            assert scroll.viewport().height() >= scroll.widget().sizeHint().height()
            assert not scroll.verticalScrollBar().isVisible()
    finally:
        dialog.close()
        dialog.deleteLater()
        qt_helpers.flush_deferred_deletes()
        theme.apply("light")
