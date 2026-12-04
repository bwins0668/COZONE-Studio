"""A queued library callback must tolerate its original Qt window already being gone."""
import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QEventLoop, QTimer

from cozone.core.library import Library
from cozone.gui.library_dialog import LibraryDialog
from tests import qt_helpers


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def test_queued_autofetch_after_original_window_deletion_is_harmless(og_tmp, fresh_appdata):
    lib = Library(og_tmp / "closed-library.db")
    widget = LibraryDialog(lib, str(og_tmp / "downloads"))
    failures = []
    loop = QEventLoop()
    try:
        widget.show()
        assert widget.wait_idle(10)
        widget.shutdown()
        widget.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)

        def deliver_late_callback():
            try:
                widget._maybe_autofetch()
            except Exception as error:
                failures.append((type(error).__name__, str(error)))
            finally:
                loop.quit()

        QTimer.singleShot(0, deliver_late_callback)
        deadline = QTimer()
        deadline.setSingleShot(True)
        deadline.timeout.connect(loop.quit)
        deadline.start(5000)
        loop.exec()
        deadline.stop()
        assert not failures, failures
    finally:
        # shutdown has already disconnected and released the real query/preview workers.
        lib.close()
