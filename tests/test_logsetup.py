"""core.logsetup: the GUI process writes ``cozone.*`` logger output to logs/app.log (rotating)."""
from __future__ import annotations

import logging

from cozone.core import logsetup, updater


def test_setup_logging_writes_rotating_app_log(og_tmp):
    folder = og_tmp / "logs"
    try:
        path = logsetup.setup_logging(folder=folder)
        assert path == folder / "app.log"
        assert logsetup.setup_logging(folder=folder) == path, "idempotent: one handler"
        log = logging.getLogger("cozone")
        handlers = [h for h in log.handlers if getattr(h, "_og_app_log", False)]
        assert len(handlers) == 1 and handlers[0].maxBytes == logsetup.MAX_BYTES and handlers[0].backupCount == 3
        assert updater.log.name == f"{logsetup.LOGGER_NAME}.updater"
        updater.log.info("checking %s", "pypi")
        updater.log.debug("hidden at INFO")
        handlers[0].flush()
        text = path.read_text("utf-8")
        assert "cozone.updater: checking pypi" in text and "INFO" in text and "hidden" not in text
        # rotation keeps at most 3 backups
        big = "x" * 4000
        for _ in range(600):
            logging.getLogger("cozone.scheduler").warning(big)
        rotated = sorted(p.name for p in folder.iterdir())
        assert "app.log" in rotated and "app.log.1" in rotated and "app.log.4" not in rotated
        assert all(p.stat().st_size <= logsetup.MAX_BYTES + 5000 for p in folder.iterdir())
    finally:
        logsetup.teardown_logging()
    assert not [h for h in logging.getLogger("cozone").handlers if getattr(h, "_og_app_log", False)]


def test_setup_logging_defaults_to_the_app_logs_dir(fresh_appdata):
    try:
        path = logsetup.setup_logging()
        assert path is not None and path.parent == fresh_appdata / "logs" and path.name == "app.log"
    finally:
        logsetup.teardown_logging()


def test_setup_logging_survives_unwritable_folder(og_tmp):
    blocker = og_tmp / "file_not_dir"
    blocker.write_text("x", "utf-8")
    try:
        assert logsetup.setup_logging(folder=blocker / "logs") is None
    finally:
        logsetup.teardown_logging()
