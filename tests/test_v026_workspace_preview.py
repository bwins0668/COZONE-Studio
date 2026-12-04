"""Real-source offscreen workspace evidence, in normally exiting Qt subprocesses.

No fake factory/controller/store, online search, queue admission, proxy start, desktop
capture or installed application is used. Preview rows are explicitly labelled local
fixtures and inserted only into the real display models, never the scheduler queue.
Set OG_WORKSPACE_PREVIEW_ROOT to an absent/new owned Temp/og/v026-workspace-preview-*
directory to retain reproducible PNG and JSON evidence outside pytest's scratch tree.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import traceback


def _render(root: Path, output: Path, scheme: str) -> int:
    # This child is started only after all six paths and Qt's offscreen backend
    # have been set. Never reset them after importing Qt or the application.
    for key in ("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP"):
        assert Path(os.environ[key]).resolve().is_relative_to(output.resolve())
    assert os.environ["QT_QPA_PLATFORM"] == "offscreen"
    sys.path.insert(0, str(root))
    import socket
    import ipaddress

    network_attempts = []
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex
    original_getaddrinfo = socket.getaddrinfo

    def loopback(address):
        if not isinstance(address, tuple):
            return True  # AF_UNIX/local IPC is not an Internet request
        try:
            return ipaddress.ip_address(address[0]).is_loopback
        except ValueError:
            return str(address[0]).lower() == "localhost"

    def connect(sock, address):
        if not loopback(address):
            network_attempts.append(repr(address))
            raise RuntimeError("External network is disabled for offscreen evidence")
        return original_connect(sock, address)

    def connect_ex(sock, address):
        if not loopback(address):
            network_attempts.append(repr(address))
            raise RuntimeError("External network is disabled for offscreen evidence")
        return original_connect_ex(sock, address)

    def getaddrinfo(host, *args, **kwargs):
        if host and not loopback((host, 0)):
            network_attempts.append(str(host))
            raise RuntimeError("External DNS is disabled for offscreen evidence")
        return original_getaddrinfo(host, *args, **kwargs)

    socket.socket.connect, socket.socket.connect_ex, socket.getaddrinfo = connect, connect_ex, getaddrinfo
    from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QTimer, Qt, qInstallMessageHandler
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
    from cozone.core.models import TaskSpec
    from cozone.core.resource_models import ResourceHit
    from cozone.core.resource_rules import load_builtin_catalog
    from cozone.core.settings import Settings, app_dir
    from cozone.core.task_state import DONE, FAILED, PAUSED, TaskState
    from cozone.gui import theme
    from cozone.gui.main_window import MainWindow
    from cozone.gui.resource_search_dialog import ResourceSearchWidget
    from cozone.gui.resource_search_controller import ResourceSearchController
    from cozone.gui.qthreads import wait_orphans

    builtin_sources = load_builtin_catalog().sources

    errors, qt_messages = [], []
    report = {"scheme": scheme, "backend": "offscreen", "source": "actual MainWindow / actual resource factory",
              "fixtures": "display-only local demo rows; not online results or admitted downloads", "pages": {},
              "builtin_catalog_count": len(builtin_sources),
              "network_attempts": network_attempts, "errors": errors, "qt_messages": qt_messages,
              "layout_issues": [], "focus_issues": []}

    def exception_hook(kind, value, tb):
        errors.append("".join(traceback.format_exception(kind, value, tb)))

    sys.excepthook = exception_hook
    qInstallMessageHandler(lambda kind, context, text: qt_messages.append(text))
    app = QApplication(["OmniGrab-workspace-source-preview"])
    app.setQuitOnLastWindowClosed(False)
    theme.bootstrap(app, scheme)
    settings = Settings()
    settings.out_dir = str(output / "demo-downloads")
    settings.restore_tasks = settings.check_updates = settings.auto_update_kernel = False
    settings.health_probe, settings.health_probe_scope = False, "off"
    settings.watch_clipboard, settings.sub_auto_hours = False, 0
    settings.onboarding_state = "done"
    settings.max_tasks = 0
    window = MainWindow(settings)
    window._set_paused(True)
    assert Path(app_dir()).resolve().is_relative_to(output.resolve())
    assert window.workspace_shell.resource_widget is None
    window.resize(1180, 760)
    window.show()
    window.activateWindow()
    # The input is real; assigning text does not resolve links or submit downloads.
    window.input.setPlainText("https://www.youtube.com/watch?v=local-demo\nhttps://x.com/local_demo/status/123")
    window.notify("本地离屏演示：未联网搜索，未提交下载，未启动代理。", timeout_ms=0)
    original_input, original_table = window.input, window.table
    output.mkdir(parents=True, exist_ok=True)

    def rect_of(widget, ancestor):
        point = widget.mapTo(ancestor, QPoint(0, 0))
        return [point.x(), point.y(), widget.width(), widget.height()]

    def evidence(key, size_name):
        page = window.workspace_shell.pages[key]
        focus = app.focusWidget()
        viewport = page.scroll.viewport()
        info = {"window_size": [window.width(), window.height()],
                "dpr": window.devicePixelRatioF(), "viewport": [viewport.width(), viewport.height()],
                "outer_horizontal_maximum": page.scroll.horizontalScrollBar().maximum(),
                "outer_vertical_maximum": page.scroll.verticalScrollBar().maximum(),
                "content_minimum": [page.content.minimumWidth(), page.content.minimumHeight()],
                "content_size": [page.content.width(), page.content.height()],
                "focus_type": type(focus).__name__ if focus else None,
                "focus_name": focus.accessibleName() if focus else None,
                "original_input": window.input is original_input, "original_table": window.table is original_table}
        if key == "capture":
            assert window.input.isVisible() and not window.table.isVisible()
            info["input"] = rect_of(window.input, viewport)
            info["primary_action"] = rect_of(window.go_btn, viewport)
            info["focus_is_input"] = focus is window.input
        elif key == "resources":
            resource = window.workspace_shell.resource_widget
            assert isinstance(resource, ResourceSearchWidget)
            assert isinstance(resource.controller, ResourceSearchController)
            assert resource.source_model.rowCount() == len(resource.controller.sources) == len(builtin_sources)
            assert tuple(resource.controller.sources) == builtin_sources
            assert resource.proxy_button.isVisible()
            assert hasattr(resource, "download_requested")
            assert resource.download_queue_button is None or not resource.download_queue_button.isEnabled(), \
                "an empty search cannot admit downloads"
            info.update({"catalog_count": resource.source_model.rowCount(),
                         "catalog_label": resource.catalog_label.text(),
                         "catalog_label_rect": rect_of(resource.catalog_label, viewport),
                         "keyword": rect_of(resource.keyword, viewport),
                         "proxy_action": rect_of(resource.proxy_button, viewport),
                         "copy_action": rect_of(resource.copy_button, viewport),
                         "detail_read_action": rect_of(resource.enrich_button, viewport),
                         "source_table": rect_of(resource.source_table, viewport),
                         "result_table": rect_of(resource.table, viewport),
                         "focus_is_keyword": focus is resource.keyword,
                         "controller_state": resource.controller.state})
        else:
            assert window.table.isVisible() and not window.input.isVisible()
            info["table"] = rect_of(window.table, viewport)
            info["focus_is_table"] = focus is window.table
            info["display_rows"] = window.model.rowCount()
        for name, value in info.items():
            if name.startswith("focus_is_") and not value:
                report["focus_issues"].append(f"{key}-{size_name}: {name} is false")
        if info["outer_horizontal_maximum"]:
            report["layout_issues"].append(
                f"{key}-{size_name}: horizontal scroll {info['outer_horizontal_maximum']} px")
        for name in ("primary_action", "proxy_action", "copy_action", "detail_read_action",
                     "keyword", "catalog_label_rect"):
            if name in info:
                x, y, width, height = info[name]
                if x < 0 or y < 0 or x + width > viewport.width() or y + height > viewport.height():
                    report["layout_issues"].append(f"{key}-{size_name}: {name} extends outside viewport")
        image = output / f"{scheme}-{key}-{size_name}.png"
        assert window.grab().save(str(image), "PNG")
        info["png"] = str(image)
        report["pages"][f"{key}-{size_name}"] = info

    def prepare_resource_fixtures():
        resource = window.workspace_shell.resource_widget
        assert resource.controller.state == "idle"
        assert not resource.controller.hits
        resource.keyword.setText("本地演示（未发起搜索）")
        source = resource.controller.sources[0]
        hits = tuple(ResourceHit(source_id=source.id, source_name=source.name,
                                 title=f"[本地演示，非在线结果] 示例素材 {number}",
                                 magnet="magnet:?xt=urn:btih:" + f"{number:040x}",
                                 size_bytes=number * 1024 ** 3, date_text="未知")
                     for number in (1, 2, 3))
        resource._total_loaded = len(hits)
        resource._pending_hits = hits
        resource._flush_hits()
        resource.status.setText(f"仅显示本地演示数据；{len(builtin_sources)} 条公开规则尚未做在线可用性验证。")
        assert not resource.controller.hits and resource.controller.state == "idle"

    def prepare_download_fixtures():
        for number, status, platform, message in (
                (1, PAUSED, "youtube", "本地显示演示：未入队"),
                (2, DONE, "x", "本地显示演示：不代表真实文件"),
                (3, FAILED, "instagram", "本地显示演示：不执行重试")):
            spec = TaskSpec(f"https://example.invalid/local-demo/{number}", platform, "post", settings.out_dir,
                            id=f"preview-local-{number}")
            state = TaskState(spec, status=status, total=3, ok=3 if status == DONE else 0, message=message)
            window.model.upsert(state)
        window._facets_refresh()
        window._update_filter_count()
        assert not window.sched.tasks

    steps = []
    for size_name, width, height in (("desktop", 1180, 760), ("small", 720, 480)):
        def capture(size_name=size_name, width=width, height=height):
            window.resize(width, height)
            window.set_workspace("capture", focus=True)
        steps.append(capture)
        steps.append(lambda size_name=size_name: evidence("capture", size_name))
        def resources():
            QTest.mouseClick(window.workspace_nav["resources"], Qt.LeftButton)
            assert window.workspace_shell.resource_widget is not None, window.notices.current
            if window.workspace_shell.resource_widget.keyword.text() == "":
                prepare_resource_fixtures()
        steps.append(resources)
        steps.append(lambda size_name=size_name: evidence("resources", size_name))
        def downloads():
            QTest.mouseClick(window.workspace_nav["downloads"], Qt.LeftButton)
            if window.model.rowCount() == 0:
                prepare_download_fixtures()
        steps.append(downloads)
        steps.append(lambda size_name=size_name: evidence("downloads", size_name))

    def proxy_entry():
        window.resize(1180, 760)
        window.set_workspace("resources", focus=True)
        resource = window.workspace_shell.resource_widget
        QTest.mouseClick(resource.proxy_button, Qt.LeftButton)
        dialog = window._resource_proxy_dialog
        assert dialog.isVisible()
        assert window._resource_proxy_manager.endpoint is None
        report["proxy"] = {"visible": True, "endpoint": None, "core_state": window._resource_proxy_manager.state,
                           "png": str(output / f"{scheme}-proxy-entry.png")}
        assert dialog.grab().save(report["proxy"]["png"], "PNG")
        dialog.close()

    steps.append(proxy_entry)
    state = {"index": 0, "done": False}

    def finish():
        if state["done"]:
            return
        state["done"] = True
        try:
            window._quitting = True
            window._quit_force = True
            window._shutdown()
            window.hide()
            for timer in window.findChildren(QTimer):
                timer.stop()
            if window.library is not None:
                window.library.close()
            assert wait_orphans(5000)
            assert not window.sched.tasks and not network_attempts
            assert 'libtorrent' not in sys.modules
            window.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        except BaseException:
            errors.append(traceback.format_exc())
        report["cleanup_complete"] = not errors
        (output / f"{scheme}-report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), "utf-8")
        QTimer.singleShot(0, app.quit)

    def advance():
        try:
            if state["index"] == len(steps):
                finish()
                return
            action = steps[state["index"]]
            state["index"] += 1
            action()
        except BaseException:
            errors.append(traceback.format_exc())
            finish()
            return
        QTimer.singleShot(100, advance)

    QTimer.singleShot(100, advance)
    QTimer.singleShot(20000, lambda: (errors.append("event-loop deadline exceeded"), finish())
                     if not state["done"] else None)
    loop_code = app.exec()
    report["event_loop_exit"] = loop_code
    report["native_exit"] = "normal return; no os._exit/TerminateProcess"
    (output / f"{scheme}-report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), "utf-8")
    print("WORKSPACE_PREVIEW " + json.dumps({"scheme": scheme, "output": str(output), "errors": errors,
                                           "event_loop_exit": loop_code}, ensure_ascii=False), flush=True)
    return 1 if errors or loop_code else 0


def test_real_workspaces_source_preview(og_tmp):
    root = Path(__file__).resolve().parents[1]
    configured = os.environ.get("OG_WORKSPACE_PREVIEW_ROOT")
    output = Path(configured) if configured else og_tmp / "workspace-source-preview"
    output.mkdir(parents=True, exist_ok=True)
    for scheme in ("light", "dark"):
        target = output / scheme
        target.mkdir()
        env = os.environ.copy()
        for key in ("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP"):
            directory = target / "isolation" / key
            directory.mkdir(parents=True)
            env[key] = str(directory)
        env.update(QT_QPA_PLATFORM="offscreen", QT_SCALE_FACTOR="1", OG_VISITOR="0", OG_XHS_BROWSER="0",
                   PYTHONDONTWRITEBYTECODE="1")
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            env.pop(key, None)
        result = subprocess.run([sys.executable, "-B", "-X", "utf8", "-I", str(Path(__file__).resolve()),
                                 "--render", str(root), str(target), scheme], cwd=root,
                                env=env, capture_output=True, text=True, encoding="utf-8", timeout=40)
        (target / "process.stdout.txt").write_text(result.stdout, "utf-8")
        (target / "process.stderr.txt").write_text(result.stderr, "utf-8")
        assert result.returncode == 0, result.stdout + result.stderr
        report = json.loads((target / f"{scheme}-report.json").read_text("utf-8"))
        assert not report["errors"] and not report["network_attempts"]
        assert not report["focus_issues"], report["focus_issues"]
        assert report["event_loop_exit"] == 0 and report["cleanup_complete"]
        assert report["proxy"]["visible"] and report["proxy"]["endpoint"] is None
        assert len(report["pages"]) == 6
        for key, page in report["pages"].items():
            assert Path(page["png"]).is_file()
            assert page["original_input"] and page["original_table"]
            if key.startswith("resources"):
                assert page["catalog_count"] == report["builtin_catalog_count"]
                assert page["controller_state"] == "idle"


if __name__ == "__main__":
    assert sys.argv[1] == "--render"
    raise SystemExit(_render(Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4]))
