"""Finite real Main menu/worker acceptance using two fixed public HTTPS files.

Search hits are controlled catalogue records; details use original public
providers. The original Main confirmation, Scheduler, CLI and transport remain.
"""

from __future__ import annotations

import hashlib
from contextlib import contextmanager
import io
import json
from pathlib import Path
import struct
import sys
import time
import wave
import zipfile
import xml.etree.ElementTree as ET

CASE_ID = "collection_direct_download"
SCHEMA = "cozone.collection-direct-download-selfcheck.v029"
SCENARIOS = ("music_direct_menu", "ebook_direct_menu")
SUPPORTED_PRODUCT_VERSIONS = (
    "0.29.0", "0.30.0", "0.31.0", "0.32.0", "0.33.0",
    "0.34.0", "0.35.0", "0.36.0", "0.37.0", "0.38.0", "0.39.0", "0.40.0", "0.41.0", "0.42.0", "0.43.0", "0.44.0",
    "0.45.0", "0.46.0", "0.47.0", "0.48.0", "0.49.0", "0.50.0", "0.51.0", "0.52.0", "0.53.0", "0.54.0", "0.55.0",
    "0.56.0", "0.57.0", "0.58.0", "0.59.0", "0.60.0", "0.61.0", "0.62.0", "0.63.0", "0.64.0", "0.65.0", "0.66.0",
)
RATE, CHANNELS, SAMPLES, DEPTH = 96000, 1, 9600, 24
PUBLIC_SAMPLES = (
    {
        "scenario": "music_direct_menu",
        "kind": "music",
        "provider_id": "commons_music",
        "query": "Bach Astier",
        "item_id": "38902824",
        "option_id": "original:a9ce22951209a1b50d86244d251a50d8e55f731a",
        "format": "flac",
        "source_page_url": "https://commons.wikimedia.org/wiki/File:Bach_Astier_15.flac",
        "file_url": "https://upload.wikimedia.org/wikipedia/commons/4/44/Bach_Astier_15.flac?utm_source=commons.wikimedia.org&utm_campaign=imageinfo&utm_content=original",
        "expected_bytes": 587565,
        "expected_sha256": "609e94d7b4475b0a213b12458732e56a3db4c306b9e6a9a94712be9ebb549542",
        "sample_rate": 44100,
        "bit_depth": 16,
        "channels": 2,
        "total_samples": 583931,
        "expected_pcm_bytes": 2335724,
        "expected_pcm_md5": "67633e637b60012616409d7f836add9d",
    },
    {
        "scenario": "ebook_direct_menu",
        "kind": "ebooks",
        "provider_id": "gutenberg",
        "query": "Pride and Prejudice",
        "item_id": "1342",
        "option_id": "d506fc0348d5ff23441c1d30",
        "format": "epub",
        "source_page_url": "https://www.gutenberg.org/ebooks/1342",
        "file_url": "https://gutenberg.pglaf.org/cache/epub/1342/pg1342.epub",
        "expected_bytes": 609131,
        "expected_sha256": "cb0d439ee71c4a14f18249759ad5bf1f753b201a298ccb0b10b53536bf5818b6",
        "members": 24,
        "spine_count": 17,
        "opf_path": "OEBPS/content.opf",
        "opf_sha256": "6c345c5200774cf2e032aae51330fad4153882d331e643773c23d107906bc7b4",
    },
)


class DirectDownloadPreparationPending(RuntimeError):
    """A prepared candidate must never become a successful resource receipt."""


def run_collection_direct_download_case(sandbox):
    """Run only with integrated producer/version and immutable public samples."""
    from cozone import __version__

    return _run_for_version(sandbox, __version__)


def _version_gate(version):
    """Accept only the exact product versions whose caller may run this gate.

    Admission is not a claim that any future product has passed the workflow.
    """
    if not isinstance(version, str) or version not in SUPPORTED_PRODUCT_VERSIONS:
        raise DirectDownloadPreparationPending("integrated producer/version is required; no case was executed")


def _run_for_version(sandbox, version):
    """Private pure-version seam; the public caller always supplies its real version."""
    _version_gate(version)
    if tuple(row["scenario"] for row in PUBLIC_SAMPLES) != SCENARIOS:
        raise DirectDownloadPreparationPending("the two immutable public representatives are not prepared")
    return _execute_main_workflow(Path(sandbox))


def pcm24_bytes():
    """Deterministic packed signed PCM24 whose effective low bytes are nonzero."""
    return b"".join(
        (((index * 104729) % 0xE00001) - 0x700000).to_bytes(3, "little", signed=True) for index in range(SAMPLES)
    )


def pcm32_reference(packed):
    """FFmpeg's pcm_s32le left-aligns PCM24: low byte is padding, not evidence."""
    if len(packed) != SAMPLES * CHANNELS * 3:
        raise ValueError("owned PCM24 byte count differs from its recipe")
    return b"".join(
        struct.pack("<i", int.from_bytes(packed[index : index + 3], "little", signed=True) << 8)
        for index in range(0, len(packed), 3)
    )


def wave24_bytes():
    output = io.BytesIO()
    with wave.open(output, "wb") as stream:
        stream.setnchannels(CHANNELS)
        stream.setsampwidth(3)
        stream.setframerate(RATE)
        stream.writeframes(pcm24_bytes())
    return output.getvalue()


def pdf_bytes():
    content = b"BT /F1 12 Tf 20 250 Td (COZONE synthetic connection fixture) Tj ET\n"
    objects = [
        b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Count 1/Kids[3 0 R]>>",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 300 300]/Resources<</Font<</F1 4 0 R>>>>/Contents 5 0 R>>",
        b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
        b"<</Length " + str(len(content)).encode() + b">>\nstream\n" + content + b"endstream",
    ]
    raw, offsets = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n"), [0]
    for number, body in enumerate(objects, 1):
        offsets.append(len(raw))
        raw.extend(str(number).encode() + b" 0 obj\n" + body + b"\nendobj\n")
    xref = len(raw)
    raw.extend(b"xref\n0 6\n0000000000 65535 f \n")
    for offset in offsets[1:]:
        raw.extend(f"{offset:010} 00000 n \n".encode())
    raw.extend(b"trailer\n<</Size 6/Root 1 0 R>>\nstartxref\n" + str(xref).encode() + b"\n%%EOF\n")
    return bytes(raw)


def flac_encode_command(bundled_executable, owned_wav, owned_flac):
    """Recipe only: this preparation never starts the returned command."""
    return [
        str(bundled_executable),
        "-nostdin",
        "-hide_banner",
        "-v",
        "error",
        "-n",
        "-i",
        str(owned_wav),
        "-map",
        "0:a:0",
        "-c:a",
        "flac",
        "-sample_fmt",
        "s32",
        "-bits_per_raw_sample",
        "24",
        str(owned_flac),
    ]


def pcm_decode_command(bundled_executable, owned_audio, owned_s32le):
    return [
        str(bundled_executable),
        "-nostdin",
        "-hide_banner",
        "-v",
        "error",
        "-xerror",
        "-err_detect",
        "crccheck+bitstream+buffer+explode",
        "-protocol_whitelist",
        "file,pipe",
        "-f",
        "flac",
        "-i",
        str(owned_audio),
        "-map",
        "0:a:0",
        "-c:a",
        "pcm_s32le",
        "-f",
        "s32le",
        "-n",
        str(owned_s32le),
    ]


def source_entry(origin, kind):
    if kind not in ("music", "ebooks"):
        raise ValueError("unknown fixture collection kind")
    return {
        "id": "owned_direct_" + kind,
        "name": "Owned direct fixture " + kind,
        "kind": kind,
        "provider": "json",
        "enabled": True,
        "config": {
            "search_url": origin + "/" + kind + "/search?q={query}",
            "detail_url": origin + "/" + kind + "/detail/{id}",
        },
    }


def metadata_routes(origin, kind):
    """Real JSON-provider DTOs, not a fake Controller or download engine."""
    quality = {
        "codec": "flac",
        "container": "flac",
        "sample_rate": RATE,
        "bit_depth": DEPTH,
        "channels": CHANNELS,
        "lossless": True,
        "label": "Owned declaration; inspect and decode actual bytes",
    }

    def option(option_id, path, format_, mime, *, original=True, audio_quality=None):
        result = {
            "id": option_id,
            "title": "Owned " + option_id,
            "url": origin + path,
            "format": format_,
            "mime": mime,
            "availability": "public",
            "is_original": original,
            "source_url": origin + "/record/owned",
            "recording_id": "owned",
            "license": "Original generated fixture",
        }
        if audio_quality is not None:
            result["quality"] = audio_quality
        return result

    options = (
        [
            option("flac16", "/unused-16.flac", "flac", "audio/flac", audio_quality=dict(quality, bit_depth=16)),
            option("flac24", "/owned-24.flac", "flac", "audio/flac", audio_quality=quality),
        ]
        if kind == "music"
        else [
            option("derived_epub", "/derived-book.epub", "epub", "application/epub+zip", original=False),
            option("original_pdf", "/owned-book.pdf", "pdf", "application/pdf"),
        ]
    )
    items = [
        {
            "id": "owned",
            "title": "Owned direct-download fixture",
            "artists": ["Synthetic creator"],
            "language": "en",
            "source_url": origin + "/record/owned",
            "license": "Original generated fixture",
        }
    ]
    return {
        "/" + kind + "/search": ("application/json", json.dumps({"items": items}).encode()),
        "/" + kind + "/detail/owned": ("application/json", json.dumps({"options": options}).encode()),
    }


def scenario_snapshot(window, page, observed_workers, output_root):
    """Concrete counters for idle, search, selection, menu dismissal and decline."""
    root = Path(output_root)
    return {
        "at_monotonic": time.monotonic(),
        "task_ids": sorted(window.sched.tasks),
        "worker_pids": [row["pid"] for row in observed_workers],
        "controller_physical_active": page.controller.physical_active_count,
        "payload_files": [str(path) for path in sorted(root.rglob("*")) if path.is_file()] if root.exists() else [],
        "staging_paths": [
            str(path)
            for path in sorted(root.rglob("*"))
            if path.name.startswith(".og-connection-") or path.name.endswith((".ogmedia", ".part", ".tmp"))
        ]
        if root.exists()
        else [],
    }


def manual_resolution_snapshot(page, kind):
    """Observe actual controls; never equate not clicking them with hidden UI."""
    controls = (
        [("resolve_button", getattr(page, "resolve_button", None))]
        if kind == "music"
        else [("details_button", getattr(page, "details_button", None))]
    )
    return [
        {
            "attribute": name,
            "present": widget is not None,
            "class": type(widget).__name__ if widget is not None else None,
            "object_name": widget.objectName() if widget is not None else None,
            "text": widget.text() if widget is not None else None,
            "visible": widget.isVisible() if widget is not None else None,
            "enabled": widget.isEnabled() if widget is not None else None,
        }
        for name, widget in controls
    ]


def _pump(app):
    from PySide6.QtCore import QCoreApplication, QEvent

    app.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def _until(app, predicate, seconds=12):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        _pump(app)
        if predicate():
            return
        time.sleep(0.005)
    raise AssertionError("bounded real menu/Main condition timed out")


def _mouse_click(app, widget, point, event_rows, on_update=None):
    """Actual QWidget mouse dispatch, without QtTest, emit or direct callback."""
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QMouseEvent

    if not widget.isVisible() or not widget.isEnabled():
        raise AssertionError("the actual mouse target is unavailable")
    identity = {"class": type(widget).__name__, "object_name": widget.objectName(), "local": [point.x(), point.y()]}
    global_point = widget.mapToGlobal(point)
    for type_, buttons in (
        (QEvent.Type.MouseButtonPress, Qt.MouseButton.LeftButton),
        (QEvent.Type.MouseButtonRelease, Qt.MouseButton.NoButton),
    ):
        event = QMouseEvent(
            type_,
            QPointF(point),
            QPointF(global_point),
            Qt.MouseButton.LeftButton,
            buttons,
            Qt.KeyboardModifier.NoModifier,
        )
        row = dict(identity, event=type_.name, delivered=None, accepted=None, at_monotonic=time.monotonic())
        event_rows.append(row)
        if on_update is not None:
            on_update()
        delivered = app.sendEvent(widget, event)
        row.update(delivered=bool(delivered), accepted=event.isAccepted())
        if on_update is not None:
            on_update()


def drive_row_download(page, kind, *, row=0, evidence_path=None):
    """Click the result row's own download button with real mouse events.

    The simplified pages have no menu and no confirmation: any modal that
    appears here is a failure, and the callback under test is never called.
    """
    from PySide6.QtWidgets import QApplication, QMenu, QMessageBox, QPushButton

    app = QApplication.instance()
    if app is None or kind not in ("music", "ebooks"):
        raise AssertionError("a real Main QApplication and workspace are required")
    table = page.results_table
    button = table.cellWidget(row, table.columnCount() - 1)
    if not isinstance(button, QPushButton):
        raise AssertionError("the result row has no download button")
    table.scrollTo(table.model().index(row, 0))
    _pump(app)
    events, modals = [], []
    action = {"button_object_name": button.objectName(), "text_before": button.text(),
              "enabled": button.isEnabled(), "row": row}
    _mouse_click(app, button, button.rect().center(), events)

    menus = []

    def settled():
        box = app.activeModalWidget()
        if isinstance(box, QMessageBox):
            modals.append(type(box).__name__)
            box.close()
        menu = app.activePopupWidget()
        if isinstance(menu, QMenu) and menu is getattr(page, "_menu", None) and not menus:
            # The page lists the real quality/format choices; take the recommended first entry.
            entries = [value for value in menu.actions() if not value.isSeparator() and value.menu() is None]
            chosen = next(value for value in entries if value.isEnabled())
            menus.append({"object_name": menu.objectName(), "chosen": chosen.text(),
                          "entries": [{"text": value.text(), "enabled": value.isEnabled()} for value in entries]})
            _mouse_click(app, menu, menu.actionGeometry(chosen).center(), events)
        return bool(modals) or (page.controller.physical_active_count == 0 and not page._op and not page._queue)

    _until(app, settled, 40)
    action["text_after"] = button.text()
    result = {"driver": "qt_mouse_events", "actions": [action], "confirmations": [], "choice_menus": menus,
              "mouse_events": events, "unexpected_modals": modals}
    if evidence_path is not None:
        from .resource_connection_selfcheck import _write_json

        _write_json(Path(evidence_path), result, [])
    if modals or action["text_after"] != "已加入":
        raise AssertionError("row download did not queue directly: " + action["text_after"])
    return result


def drive_real_context_menu(page, kind, answer, *, dismiss=False, row=0, evidence_path=None):
    """Prepared real event driver based on pinned Main workflow interfaces.

    The callback under test is never called here. Root integration must provide
    the approved public HTTPS input contract first.
    """
    from PySide6.QtCore import QTimer, Qt
    from PySide6.QtGui import QContextMenuEvent
    from PySide6.QtWidgets import QApplication, QMenu, QMessageBox

    app = QApplication.instance()
    if app is None or kind not in ("music", "ebooks"):
        raise AssertionError("a real Main QApplication and workspace are required")
    action_name = "musicDownloadBest" if kind == "music" else "ebookDownloadRecommended"
    table = page.results_table
    index = table.model().index(row, 1)
    table.scrollTo(index)
    _pump(app)
    point = table.visualRect(index).center()
    if table.indexAt(point).row() != row:
        raise AssertionError("the real menu point does not hit the intended result")
    events, actions, confirmations, errors = [], [], [], []
    popup_seen, modal_seen = [], []
    driver, modal_driver, deadline = QTimer(), QTimer(), QTimer()
    driver.setInterval(5)
    modal_driver.setInterval(5)
    deadline.setSingleShot(True)

    def persist():
        if evidence_path is None:
            return
        from .resource_connection_selfcheck import _write_json

        popup, box = app.activePopupWidget(), app.activeModalWidget()
        _write_json(
            Path(evidence_path),
            {
                "actions": actions,
                "confirmations": confirmations,
                "mouse_events": events,
                "errors": errors,
                "active_popup": type(popup).__name__ if popup is not None else None,
                "active_modal": type(box).__name__ if box is not None else None,
            },
            [],
        )

    def abort():
        errors.append("bounded_menu_driver_timeout")
        persist()
        for value in (app.activePopupWidget(), app.activeModalWidget()):
            if value is not None:
                value.close()

    def drive(target):
        try:
            menu = app.activePopupWidget()
            if target == "popup" and isinstance(menu, QMenu) and not any(menu is value for value in popup_seen):
                popup_seen.append(menu)
                action = next(value for value in menu.actions() if value.objectName() == action_name)
                rectangle = menu.actionGeometry(action)
                actions.append(
                    {
                        "action_object_name": action.objectName(),
                        "enabled": action.isEnabled(),
                        "menu_parent_is_results_table": menu.parent() is table,
                        "menu_visible": menu.isVisible(),
                        "action_rect": [rectangle.x(), rectangle.y(), rectangle.width(), rectangle.height()],
                        "dismissed_without_download": bool(dismiss),
                    }
                )
                persist()
                if dismiss:
                    menu.close()  # No action activation: a negative menu-only branch.
                else:
                    if not action.isEnabled():
                        raise AssertionError("real download QAction is disabled")
                    _mouse_click(app, menu, rectangle.center(), events, persist)
            box = app.activeModalWidget()
            if target == "modal" and isinstance(box, QMessageBox) and not any(box is value for value in modal_seen):
                modal_seen.append(box)
                if dismiss or answer not in (QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No):
                    raise AssertionError("unexpected Main confirmation")
                if box.textFormat() != Qt.TextFormat.PlainText:
                    raise AssertionError("the original Main confirmation is not PlainText")
                button = box.button(answer)
                confirmations.append(
                    {
                        "title": box.windowTitle(),
                        "text": box.text(),
                        "informative": box.informativeText(),
                        "text_format": "PlainText",
                        "answer": "yes" if answer == QMessageBox.StandardButton.Yes else "no",
                    }
                )
                persist()
                if button is None:
                    raise AssertionError("the original confirmation button is absent")
                _mouse_click(app, button, button.rect().center(), events, persist)
        except Exception as error:
            errors.append(type(error).__name__)
            persist()
            for value in (app.activePopupWidget(), app.activeModalWidget()):
                if value is not None:
                    value.close()

    # Separate timers are essential: a menu mouse handler can enter Main's
    # modal event loop before it returns; that same timer cannot reenter itself.
    driver.timeout.connect(lambda: drive("popup"))
    modal_driver.timeout.connect(lambda: drive("modal"))
    deadline.timeout.connect(abort)
    driver.start()
    modal_driver.start()
    deadline.start(12000)
    try:
        context = QContextMenuEvent(QContextMenuEvent.Reason.Mouse, point, table.viewport().mapToGlobal(point))
        persist()
        app.sendEvent(table.viewport(), context)
        persist()
        _until(
            app,
            lambda: (
                bool(errors)
                or (bool(actions) and (dismiss or bool(confirmations)) and page.controller.physical_active_count == 0)
            ),
        )
        if errors or len(actions) != 1 or len(confirmations) != (0 if dismiss else 1):
            raise AssertionError("real Qt menu/Main driver failed: " + ",".join(errors))
        return {
            "driver": "qt_mouse_events",
            "actions": actions,
            "confirmations": confirmations,
            "mouse_events": events,
            "context_event_accepted": context.isAccepted(),
        }
    finally:
        driver.stop()
        modal_driver.stop()
        deadline.stop()
        persist()


def inspect_music_output(path, packed_pcm, decoded_s32le):
    """Future execution must call the real header parser and retain decoded raw."""
    from .audio_quality import inspect_audio_file

    quality = inspect_audio_file(path)
    expected = pcm32_reference(packed_pcm)
    actual = Path(decoded_s32le).read_bytes()
    return {
        "quality": quality.to_dict(),
        "expected_pcm_bytes": len(expected),
        "actual_pcm_bytes": len(actual),
        "expected_pcm_sha256": hashlib.sha256(expected).hexdigest(),
        "actual_pcm_sha256": hashlib.sha256(actual).hexdigest(),
        "packed_low_byte_nonzero_samples": sum(value != 0 for value in packed_pcm[::3]),
    }


def inspect_pdf_output(path):
    from .ebook_validation import validate_ebook_file

    return validate_ebook_file(path, "pdf")


__all__ = ["run_collection_direct_download_case"]


def _pin(path):
    raw = Path(path).read_bytes()
    return {"path": str(path), "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}


def _preflight_public_samples(sandbox):
    """Check immutable identities and Windows temporary paths before any GUI/network."""
    from urllib.parse import urlsplit
    from .media_admission import _safe_segment

    for sample in PUBLIC_SAMPLES:
        for key in ("source_page_url", "file_url"):
            value = urlsplit(sample[key])
            if value.scheme != "https" or not value.hostname or value.username or value.password or value.fragment:
                raise DirectDownloadPreparationPending("approved public HTTPS identity is incomplete")
        identity = [sample[key] for key in ("kind", "provider_id", "item_id", "option_id")]
        digest = hashlib.sha256(json.dumps(identity, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()[
            :20
        ]
        name = _safe_segment(sample["item_id"], 32) + "-" + _safe_segment(sample["option_id"], 32) + "-" + digest
        name += "." + sample["format"]
        output = sandbox / ("dm" if sample["kind"] == "music" else "de") / sample["kind"] / sample["provider_id"]
        temporary = output / ("." + name + "." + "x" * 8 + "." + "a" * 32 + ".ogmedia")
        if len(str(temporary)) >= 260:
            raise DirectDownloadPreparationPending(
                "owned public download fixture exceeds the Windows temporary path limit"
            )
        if sample["kind"] == "ebooks" and sample["option_id"] != hashlib.sha256(b"pg1342.epub").hexdigest()[:24]:
            raise DirectDownloadPreparationPending(
                "approved Gutenberg option identity differs from the current factory"
            )


@contextmanager
def _observe_workers(scheduler_module, context):
    from .resource_connection_selfcheck import _PipeTap, _job_membership

    original = scheduler_module.spawn_worker
    rows = []

    def spawn(*args, **kwargs):
        process = original(*args, **kwargs)
        input_tap, output_tap = _PipeTap(process.stdin), _PipeTap(process.stdout)
        process.stdin, process.stdout = input_tap, output_tap
        rows.append(
            {
                "process": process,
                "scenario": context["scenario"],
                "pid": process.pid,
                "command": list(process.args),
                "original_handle": int(process._handle),
                "input": input_tap,
                "output": output_tap,
                "stderr_merged": process.stderr is None,
                **_job_membership(process, args[0] if args else kwargs.get("job")),
            }
        )
        return process

    scheduler_module.spawn_worker = spawn
    try:
        yield rows
    finally:
        scheduler_module.spawn_worker = original


def _execute_main_workflow(sandbox):
    from . import media_transport
    from .resource_selfcheck_worker import _variant

    with media_transport._fixture_loopback_scope(sandbox):
        pass  # Ownership check only. No private transport scope survives this block.
    _preflight_public_samples(sandbox)
    variant = _variant()
    from cozone import __version__
    from PySide6.QtCore import QCoreApplication, Qt

    if QCoreApplication.instance() is not None:
        raise AssertionError("direct-menu acceptance needs a fresh owned QApplication")
    QCoreApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts)
    from PySide6.QtWidgets import QApplication
    from . import scheduler as scheduler_module
    from .aggregation_sources import SourceStore
    from .aggregation_models import CatalogItem, SearchPage
    from .settings import Settings, app_dir
    from .task_state import DONE, FAILED, CANCELED
    from .resource_connection_selfcheck import _job_active, _workers_finished, _write_json
    from .resource_aggregation_selfcheck import _bundled_ffmpeg, _local_ffmpeg
    from ..gui.main_window import MainWindow
    from ..gui import theme

    work = sandbox / "collection-direct-download-fixture"
    work.mkdir()
    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    theme.bootstrap(app, "light")
    if not app_dir().resolve().is_relative_to(sandbox):
        raise AssertionError("the Main fixture settings escaped their isolated profile")
    settings = Settings.load()
    settings.restore_tasks = settings.check_updates = settings.auto_update_kernel = False
    settings.watch_clipboard = settings.health_probe = settings.minimize_to_tray = False
    settings.health_probe_scope, settings.onboarding_state = "off", "done"
    settings.last_seen_version = __version__
    settings.min_free_gb, settings.max_tasks = 0, 1
    settings.limits["sites"] = 1
    settings.audios = settings.documents = True
    store = SourceStore(app_dir())
    chosen = {sample["provider_id"] for sample in PUBLIC_SAMPLES}
    entries = [dict(row, enabled=row.get("id") in chosen) for row in store.load()]
    if {row["id"] for row in entries if row["enabled"]} != chosen:
        raise AssertionError("the fixed public providers are absent from the actual source registry")
    store.save(entries)
    ffmpeg = _bundled_ffmpeg()
    scenarios, ffmpeg_calls, cleanup_errors = [], [], []
    context = {}
    window = page = None
    provider_restores = []
    initial_threads = __import__("threading").enumerate()
    with _observe_workers(scheduler_module, context) as worker_rows:
        try:
            for sample in PUBLIC_SAMPLES:
                context["scenario"] = sample["scenario"]
                folder = work / sample["scenario"]
                folder.mkdir()
                # The production temp filename adds a nonce to its stable name.
                # Keep owned test payloads short on Windows without changing any
                # user path, engine path rule or temporary-file implementation.
                output = sandbox / ("dm" if sample["kind"] == "music" else "de")
                output.mkdir()  # Main's directory picker supplies an existing root in normal use.
                settings.out_dir = str(output)
                window = MainWindow(settings)
                window.show()
                window.set_workspace(sample["kind"])
                _pump(app)
                page = window.music_workspace if sample["kind"] == "music" else window.ebook_workspace
                snapshots, attempts = [], []

                def snapshot(
                    phase, window=window, page=page, sample=sample, output=output, snapshots=snapshots, folder=folder
                ):
                    row = scenario_snapshot(
                        window,
                        page,
                        [value for value in worker_rows if value["scenario"] == sample["scenario"]],
                        output,
                    )
                    row.update(phase=phase, page_generation=int(page._generation))
                    snapshots.append(row)
                    _write_json(folder / "phase-snapshots.json", snapshots, [])
                    return row

                def no_admission(row):
                    return not row["task_ids"] and not row["payload_files"] and not row["staging_paths"]

                _until(app, lambda page=page: page.controller.physical_active_count == 0)
                _pump(app)
                first = snapshot("main_shown_without_user_action")
                if not no_admission(first) or any(row["scenario"] == sample["scenario"] for row in worker_rows):
                    raise AssertionError("Main queued work without a download action")
                controls = manual_resolution_snapshot(page, sample["kind"])
                if sample["provider_id"] not in {info.id for info in page.controller.provider_infos if info.enabled}:
                    raise AssertionError("the real public provider is missing from the workspace")
                page.provider_filter = (sample["provider_id"],)
                providers = page.controller.registry.providers()
                provider = next(value for value in providers if value.info.id == sample["provider_id"])
                original_search, original_detail = provider.search, provider.detail
                provider_restores.append((provider, original_search, original_detail))
                hit = CatalogItem(
                    sample["provider_id"],
                    sample["item_id"],
                    sample["kind"],
                    "Bach Astier 15.flac" if sample["kind"] == "music" else "Pride and Prejudice",
                    source_url=sample["source_page_url"],
                    formats=(sample["format"],),
                    evidence=("controlled-public-representative-hit",),
                )
                detail_calls = []

                def fixed_search(_query, _hit=hit, **_kwargs):
                    return SearchPage(
                        _hit.provider_id, (_hit,), warnings=("Controlled representative hit; details are live.",)
                    )

                def real_detail(item, _original=original_detail, _calls=detail_calls, _folder=folder, **kwargs):
                    options = _original(item, **kwargs)
                    _calls.append(
                        {
                            "item_id": item.item_id,
                            "provider_id": item.provider_id,
                            "options": [option.to_export_dict() for option in options],
                        }
                    )
                    _write_json(_folder / "adapter-details.json", _calls, [])
                    return options

                provider.search, provider.detail = fixed_search, real_detail
                query = page.query_edit
                query.setText(sample["query"])
                _mouse_click(app, page.search_button, page.search_button.rect().center(), [])
                _until(
                    app,
                    lambda page=page: (
                        page.controller.physical_active_count == 0 and page.results_table.model().rowCount() > 0
                    ),
                    30,
                )
                items = tuple(page._items.values())
                row_number = next(
                    (index for index, item in enumerate(items) if item.item_id == sample["item_id"]), None
                )
                if row_number is None:
                    raise AssertionError("the controlled search hit did not reach the actual Controller/workspace")
                selected_item = items[row_number]
                before = snapshot("search_completed_without_manual_resolution")
                if not no_admission(before):
                    raise AssertionError("metadata search automatically admitted a task")
                manual_clicks = []  # the simplified page has no manual resolve/details control
                if any(control["present"] for control in controls):
                    raise AssertionError("a removed manual resolution control is still on the page")
                attempts.append(
                    drive_row_download(page, sample["kind"], row=row_number, evidence_path=folder / "row-download.json")
                )
                _write_json(
                    folder / "after-yes-state.json",
                    {
                        "tasks": [state.to_dict() for state in window.sched.tasks.values()],
                        "scheduler_paused": window.sched.paused,
                    },
                    [],
                )
                _until(app, lambda window=window: len(window.sched.tasks) == 1, 15)
                state = next(iter(window.sched.tasks.values()))
                _until(app, lambda state=state: state.status in (DONE, FAILED, CANCELED), 65)
                _until(app, lambda window=window: _workers_finished(window.sched), 10)
                if state.status != DONE or state.ok != 1:
                    _write_json(folder / "failed-task-spec.json", state.spec.to_dict(), [])
                    _write_json(folder / "failed-task-state.json", state.to_dict(), [])
                    for number, record in enumerate(worker_rows):
                        if record["scenario"] == sample["scenario"]:
                            for name, raw in (("stdin", record["input"].raw), ("stdout", record["output"].raw)):
                                (folder / ("worker-" + str(number) + "-" + name + ".raw")).write_bytes(raw)
                    raise AssertionError("the real ordinary worker did not save the representative")
                files = [path for path in output.rglob("*") if path.is_file()]
                if len(files) != 1:
                    raise AssertionError("the Main action did not publish exactly one whole payload")
                target = files[0]
                output_pin = _pin(target)
                if output_pin["bytes"] != sample["expected_bytes"] or output_pin["sha256"] != sample["expected_sha256"]:
                    raise AssertionError("public source bytes changed; approved facts need explicit refresh")
                collection = state.spec.options.media["collection"]
                if (collection["provider_id"], collection["item_id"], collection["option_id"]) != (
                    sample["provider_id"],
                    sample["item_id"],
                    sample["option_id"],
                ):
                    raise AssertionError("the right-click task was bound to a different item or version")
                entry = window._collection_pages[sample["kind"]]
                result = {
                    "name": sample["scenario"],
                    "kind": sample["kind"],
                    "selection": {
                        "provider_id": collection["provider_id"],
                        "item_id": collection["item_id"],
                        "option_id": collection["option_id"],
                        "item_key": selected_item.key,
                        "page_generation": int(page._generation),
                        "main_entry_serial": int(entry.serial),
                    },
                    "default_policy": {"lossless_only": bool(getattr(page, "lossless_only", False))},
                    "main_scheduler_identity": id(window.sched),
                    "manual_resolution_controls": controls,
                    "manual_resolution_event_count": len(manual_clicks),
                    "phase_snapshots": snapshots,
                    "synthetic_catalogue_hit": True,
                    "real_search": False,
                    "real_adapter_details": detail_calls,
                    "menu_attempts": attempts,
                    "task_id": state.id,
                    "task_spec": {
                        "value": state.spec.to_dict(),
                        "pin": _write_json(folder / "task-spec.json", state.spec.to_dict(), []),
                    },
                    "state": _write_json(folder / "task-state.json", state.to_dict(), []),
                    "saved": {
                        "output": output_pin,
                        "expected_bytes": sample["expected_bytes"],
                        "expected_sha256": sample["expected_sha256"],
                        "format": sample["format"],
                    },
                    "output_root": str(output),
                    "music": None,
                    "ebook": None,
                    "worker_process_indexes": [
                        index for index, row in enumerate(worker_rows) if row["scenario"] == sample["scenario"]
                    ],
                }
                if sample["kind"] == "music":
                    from .audio_quality import inspect_audio_file

                    quality = inspect_audio_file(target)
                    if (quality.codec, quality.sample_rate, quality.bit_depth, quality.channels) != (
                        "flac",
                        sample["sample_rate"],
                        sample["bit_depth"],
                        sample["channels"],
                    ):
                        raise AssertionError("the actual FLAC header differs from the approved source")
                    decoded = folder / "decoded-output.s16le"
                    from .resource_media_transfer_selfcheck import _observe_processes, _process_receipts

                    with _observe_processes() as native_processes:
                        _local_ffmpeg(
                            [
                                str(ffmpeg),
                                "-nostdin",
                                "-hide_banner",
                                "-v",
                                "error",
                                "-xerror",
                                "-err_detect",
                                "crccheck+bitstream+buffer+explode",
                                "-protocol_whitelist",
                                "file,pipe",
                                "-f",
                                "flac",
                                "-i",
                                str(target),
                                "-map",
                                "0:a:0",
                                "-c:a",
                                "pcm_s16le",
                                "-f",
                                "s16le",
                                "-n",
                                str(decoded),
                            ],
                            folder,
                            "decode",
                            ffmpeg_calls,
                        )
                    native_receipts = _process_receipts(native_processes)
                    if len(native_receipts) != 1:
                        raise AssertionError("expected one original local decoder process")
                    ffmpeg_calls[-1]["process"] = native_receipts[0]
                    pcm = decoded.read_bytes()
                    if (
                        len(pcm) != sample["expected_pcm_bytes"]
                        or hashlib.md5(pcm).hexdigest() != sample["expected_pcm_md5"]
                    ):
                        raise AssertionError("complete public FLAC PCM differs from its STREAMINFO checksum")
                    result["music"] = {
                        "quality": quality.to_dict(),
                        "decoded_pcm": _pin(decoded),
                        "actual_pcm_md5": hashlib.md5(pcm).hexdigest(),
                        "expected_pcm_bytes": sample["expected_pcm_bytes"],
                        "expected_pcm_md5": sample["expected_pcm_md5"],
                        "full_decode_metadata": ffmpeg_calls[-1],
                    }
                else:
                    from .ebook_validation import validate_ebook_file

                    canonical = validate_ebook_file(target, "epub")
                    with zipfile.ZipFile(target) as archive:
                        opf = archive.read(sample["opf_path"])
                        root = ET.fromstring(opf)
                        spine = root.find("{http://www.idpf.org/2007/opf}spine")
                        structure = {
                            "members": len(archive.infolist()),
                            "spine_count": len(list(spine)),
                            "opf_sha256": hashlib.sha256(opf).hexdigest(),
                            "encryption_xml": "META-INF/encryption.xml" in archive.namelist(),
                        }
                    if (
                        canonical != ".epub"
                        or any(structure[key] != sample[key] for key in ("members", "spine_count", "opf_sha256"))
                        or structure["encryption_xml"]
                    ):
                        raise AssertionError("the EPUB structure differs from the approved original")
                    result["ebook"] = {"canonical_format": "epub", "validator_result": canonical, **structure}
                snapshot("yes_confirmation_saved")
                window._quitting = window._quit_force = True
                window.close()
                _until(
                    app,
                    lambda page=page, window=window: (
                        page.controller.physical_active_count == 0
                        and _workers_finished(window.sched)
                        and _job_active(window.sched) == 0
                    ),
                    10,
                )
                result.update(
                    controller_active_final=page.controller.physical_active_count,
                    scheduler_job_active_final=_job_active(window.sched),
                    main_closed=window.sched.stopped,
                )
                snapshot("closed")
                scenarios.append(result)
                provider.search, provider.detail = original_search, original_detail
                window = page = None
        finally:
            if window is not None:
                try:
                    window._quitting = window._quit_force = True
                    window.close()
                    if page is not None:
                        page.close_workspace()
                    window.sched.shutdown()
                    _until(app, lambda: _workers_finished(window.sched) and _job_active(window.sched) == 0, 8)
                except Exception as error:
                    cleanup_errors.append("main:" + type(error).__name__)
            for row in worker_rows:
                process = row["process"]
                try:
                    if process.poll() is None:
                        process.kill()
                    process.wait(timeout=5)
                except Exception as error:
                    cleanup_errors.append("worker:" + type(error).__name__)
                finally:
                    for name in ("stdin", "stdout", "stderr"):
                        try:
                            stream = getattr(process, name)
                            if stream is not None:
                                stream.close()
                        except Exception as error:
                            cleanup_errors.append("pipe:" + type(error).__name__)
                    try:
                        process._handle.Close()
                    except Exception as error:
                        cleanup_errors.append("handle:" + type(error).__name__)
            for provider, search, detail in provider_restores:
                provider.search, provider.detail = search, detail
            _pump(app)
    processes = []
    for index, row in enumerate(worker_rows):
        folder = work / row["scenario"]
        stdio = {}
        for name, raw in (("stdin", row["input"].raw), ("stdout", row["output"].raw), ("stderr", b"")):
            path = folder / ("worker-" + str(index) + "-" + name + ".raw")
            path.write_bytes(raw)
            stdio[name] = _pin(path)
        process = row["process"]
        processes.append(
            {
                "scenario": row["scenario"],
                "pid": row["pid"],
                "command": row["command"],
                "original_handle": row["original_handle"],
                "scheduler_job_handle": row["scheduler_job_handle"],
                "job_membership_query_ok": row["job_membership_query_ok"],
                "scheduler_job_member": row["scheduler_job_member"],
                "returncode": process.returncode,
                "reaped": process.returncode is not None,
                "handle_closed": process._handle.closed,
                "stderr_merged": row["stderr_merged"],
                "stdio": stdio,
                "pipes": {
                    name: {
                        "present": getattr(process, name) is not None,
                        "closed": getattr(process, name) is None or getattr(process, name).closed,
                    }
                    for name in ("stdin", "stdout", "stderr")
                },
                "cleanup_owner": "case retained original Popen and closed it after Scheduler termination",
            }
        )
    expected = {
        "mode": "main_direct_public",
        "scenario_count": 2,
        "confirmation_count": 0,
        "row_download_clicks": 2,
        "no_queue_without_download_action": True,
        "worker_count": 2,
        "worker_commands_match_runtime": True,
        "workers_in_scheduler_jobs": True,
        "whole_source_bytes_match": True,
        "music_full_decode": True,
        "ebook_structure_valid": True,
        "controller_active_final": 0,
        "scheduler_job_active_final": 0,
        "worker_handles_pipes_closed": True,
        "owned_threads_remaining": 0,
    }
    frozen = bool(getattr(sys, "frozen", False))
    command = [sys.executable, "--worker"] if frozen else [sys.executable, "-m", "cozone", "--worker"]
    threads = __import__("threading")

    def empty_phase(row, phase):
        snapshot = next(value for value in row["phase_snapshots"] if value["phase"] == phase)
        return not snapshot["task_ids"] and not snapshot["payload_files"] and not snapshot["staging_paths"]

    actual = {
        "mode": "main_direct_public",
        "scenario_count": len(scenarios),
        "confirmation_count": sum(
            len(attempt["confirmations"]) for row in scenarios for attempt in row["menu_attempts"]
        ),
        "no_queue_without_download_action": all(
            empty_phase(row, "main_shown_without_user_action")
            and empty_phase(row, "search_completed_without_manual_resolution")
            for row in scenarios
        ),
        "row_download_clicks": sum(len(attempt["actions"]) for row in scenarios for attempt in row["menu_attempts"]),
        "worker_count": len(processes),
        "worker_commands_match_runtime": all(row["command"] == command for row in processes),
        "workers_in_scheduler_jobs": all(
            row["job_membership_query_ok"] and row["scheduler_job_member"] for row in processes
        ),
        "whole_source_bytes_match": all(
            row["saved"]["output"]["sha256"] == row["saved"]["expected_sha256"]
            and row["saved"]["output"]["bytes"] == row["saved"]["expected_bytes"]
            for row in scenarios
        ),
        "music_full_decode": bool(scenarios[0]["music"])
        and scenarios[0]["music"]["actual_pcm_md5"] == PUBLIC_SAMPLES[0]["expected_pcm_md5"],
        "ebook_structure_valid": bool(scenarios[1]["ebook"]) and scenarios[1]["ebook"]["validator_result"] == ".epub",
        "controller_active_final": sum(row["controller_active_final"] for row in scenarios),
        "scheduler_job_active_final": sum(row["scheduler_job_active_final"] for row in scenarios),
        "worker_handles_pipes_closed": all(
            row["reaped"]
            and row["returncode"] == 0
            and row["handle_closed"]
            and all(pipe["closed"] for pipe in row["pipes"].values())
            for row in processes
        ),
        "owned_threads_remaining": sum(
            thread not in initial_threads
            and thread.is_alive()
            and not thread.daemon
            and thread is not threads.current_thread()
            for thread in threads.enumerate()
        ),
    }
    observations = {
        "schema": SCHEMA,
        "work_directory": str(work),
        "runtime": {"frozen": frozen, "executable": sys.executable, "variant": variant, "product_version": __version__},
        "driver": "qt_mouse_events",
        "transport_lane": "public_https",
        "fixed_samples": list(PUBLIC_SAMPLES),
        "scenarios": scenarios,
        "processes": processes,
        "ffmpeg_calls": ffmpeg_calls,
        "cleanup_errors": cleanup_errors,
        "source_scope": "Controlled hits, real adapter details and Main/worker transfer. No real-search/account claim.",
        "ffmpeg_binary": _pin(ffmpeg),
    }
    _write_json(work / "direct-download-observations.json", observations, [])
    _write_json(work / "case-result.json", {"expected": expected, "actual": actual}, [])
    if cleanup_errors or actual != expected or any(row["manual_resolution_event_count"] for row in scenarios):
        raise AssertionError("actual Main direct-download acceptance failed; retained metadata records the mismatch")
    return expected, actual, observations
