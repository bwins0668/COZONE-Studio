"""P1 regression & architecture contract tests for Studio 8.0."""
from __future__ import annotations

from pathlib import Path
import re

import pytest
from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QWidget

from cozone.core import platform_groups as PG
from cozone.core.netdisk_search_store import default_netdisk_sources
from tests import qt_helpers


@pytest.fixture(scope="module")
def app(request):
    return qt_helpers.qapp(request)


def test_p1_platform_groups_ssot_and_no_legacy_subset_drift():
    assert len(PG.ALL_NETDISK_KEYS) == 15
    assert len(PG.ALL_NETDISK_SET) == 15
    assert {"quark", "baidu", "aliyun", "uc", "pan123", "lanzou", "ctfile", "xunlei"} <= PG.ALL_NETDISK_SET
    assert {"cloud189", "cloud139", "pikpak", "gofile", "pixeldrain", "mediafire", "gdrive"} <= PG.ALL_NETDISK_SET
    assert PG.builtin_netdisk_source_count() == len(default_netdisk_sources())
    assert PG.is_netdisk_platform("gdrive") and PG.is_netdisk_platform("quark")
    assert not PG.is_netdisk_platform("youtube")

    # Verify zero hardcoded 5/7/8-netdisk subset tuples remain inside cozone/gui/studio
    studio_dir = Path(__file__).resolve().parents[1] / "cozone" / "gui" / "studio"
    legacy_pat = re.compile(r'"quark"[^)\n]*"baidu"[^)\n]*"pan123"')
    hits: list[str] = []
    for py_file in sorted(studio_dir.glob("*.py")):
        text = py_file.read_text(encoding="utf-8")
        if legacy_pat.search(text):
            hits.append(py_file.name)
    assert hits == [], f"Legacy hardcoded netdisk subset found in: {hits}"


def test_p1_accounts_signal_and_drop_overlay_paint(app, fresh_appdata):
    from cozone.core.settings import Settings
    from cozone.gui.studio.accounts_overlay import AccountsDialog
    from cozone.gui.studio.engine_host import StudioHost
    from cozone.gui.studio.widgets import DropZoneOverlay

    assert isinstance(AccountsDialog.credentials_changed, Signal)

    s = Settings()
    s.check_updates = False
    s.health_probe = False
    host = StudioHost(s)
    try:
        dlg = AccountsDialog(host)
        emitted = []
        dlg.credentials_changed.connect(lambda: emitted.append(True))
        dlg.credentials_changed.emit()
        assert emitted == [True]
        dlg.close()
        dlg.deleteLater()
    finally:
        host.shutdown()
        host.deleteLater()

    parent = QWidget()
    parent.resize(400, 300)
    ov = DropZoneOverlay(parent)
    ov.setGeometry(0, 52, 400, 248)
    ov._veil_t = 0.8
    img = QImage(400, 248, QImage.Format_ARGB32)
    img.fill(Qt.transparent)
    ov.render(img)
    # Non-zero alpha should be painted into background when _veil_t > 0
    assert img.pixelColor(4, 4).alpha() > 0
    parent.deleteLater()
