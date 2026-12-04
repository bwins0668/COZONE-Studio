"""Real-path probe of the isolated workspace: real widgets, real client, real threads, real network.

    python tools/db_realpath_probe.py --anonymous            (default; offscreen, no account)
    python tools/db_realpath_probe.py --interactive-login    (visible; the user types into the real dialog)
    python tools/db_realpath_probe.py --exe PATH             (installed build: --selfcheck + bundled modules;
                                                              a frozen exe cannot run this script)

The profile (APPDATA / LOCALAPPDATA / USERPROFILE) is always a fresh temp directory, set before cozone is
imported: a remembered account on this machine is never read.  The first broken link decides the exit code
(``EXIT_CODES``); 0 = all good.  The summary JSON goes to ``--json`` (default: the temp directory).
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

EXIT_CODES: dict[str, int] = {
    "setup": 10, "four_click_entry": 11, "portal_open": 12, "catalog": 13, "posters": 14,
    "cover_click": 15, "detail_geometry": 16, "detail_state": 17, "detail_text_visible": 18,
    "detail_login_button": 19, "esc_back": 20, "button_back": 21, "exit_esc": 22, "exit_button": 23,
    "exit_host_switch": 24, "wall_clickable": 25, "expand_levels": 26, "player_window": 27,
    "player_closed_on_exit": 28, "no_disk_traces": 29, "login": 30, "detail_loading_visible": 31, "detail_content": 32, "seven_elements": 33,
    "playable_category": 34, "search": 35, "trailer": 36, "play": 37,
    "exe_missing": 40, "exe_selfcheck": 41, "exe_modules": 42,
    "deadline": 90, "crash": 91,
}
BUNDLED_MODULES = ("cozone.core.db_diag", "cozone.gui.studio.db_detail_page",
                   "cozone.gui.studio.javdb_workspace", "cozone.gui.studio.javdb_player_window",
                   "cozone.gui.studio.db_detail_sections", "cozone.gui.studio.db_gallery",
                   "cozone.gui.studio.player_tools")
PUBLIC_TEST_STREAM = "https://test-streams.mux.dev/x36xhzz/x36xhzz.m3u8"   # not a catalog title
MIN_PANE = 420


class ProbeStop(Exception):
    """A broken link nothing further can be walked behind."""


class Report:
    """Ordered step results; the first failure decides the exit code."""

    def __init__(self, mode: str) -> None:
        self.mode = mode
        self.steps: list[dict] = []
        self.t0 = time.monotonic()

    def add(self, step: str, ok: bool, detail="", *, stop: bool = False) -> bool:
        if step not in EXIT_CODES:
            raise KeyError(step)
        row = {"step": step, "ok": bool(ok), "detail": str(detail)[:400],
               "t": round(time.monotonic() - self.t0, 2)}
        self.steps.append(row)
        print(f"[{'ok' if ok else 'FAIL'}] {step}: {row['detail']}", file=sys.stderr, flush=True)
        if stop and not ok:
            raise ProbeStop(step)
        return bool(ok)

    @property
    def exit_code(self) -> int:
        if not self.steps:
            return EXIT_CODES["setup"]
        return next((EXIT_CODES[s["step"]] for s in self.steps if not s["ok"]), 0)

    def as_dict(self) -> dict:
        return {"mode": self.mode, "exit_code": self.exit_code, "steps": self.steps,
                "elapsed_s": round(time.monotonic() - self.t0, 2)}

    def write(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.as_dict(), ensure_ascii=False, indent=2), encoding="utf-8")


def wait_until(cond, timeout: float, pump=lambda: None, *, sleep=time.sleep, clock=time.monotonic) -> bool:
    """Pump events until ``cond()``; checked at least once, also at the deadline."""
    end = clock() + timeout
    while True:
        pump()
        if cond():
            return True
        if clock() >= end:
            return False
        sleep(0.02)


def fill_ratio(inner: tuple[int, int], outer: tuple[int, int]) -> float:
    """Area share of ``outer`` covered by ``inner`` (the 100x30 orphan host gives ~0)."""
    area = outer[0] * outer[1]
    return (inner[0] * inner[1]) / area if area > 0 else 0.0


def isolate_profile(env=None) -> Path:
    """Redirect every profile root to a fresh temp dir; call before importing cozone."""
    env = os.environ if env is None else env
    base = Path(tempfile.mkdtemp(prefix="og_db_probe_"))
    for key in ("APPDATA", "LOCALAPPDATA", "USERPROFILE"):
        env[key] = str(base)
    env.update(OG_DISABLE_BRIDGE="1", OG_SKIP_ONBOARDING="1", OG_SKIP_UPDATE_CHECK="1")
    return base


def visible_in_window(widget) -> bool:
    """Shown, and not clipped away by any ancestor (a hidden or zero-size host is how black pages pass tests)."""
    try:
        return bool(widget.isVisible()) and not widget.visibleRegion().isEmpty()
    except RuntimeError:
        return False


# ------------------------------------------------------------------------------------------- exe mode
def probe_exe(exe: Path, rep: Report, *, run=subprocess.run) -> None:
    rep.add("exe_missing", exe.is_file(), exe.name, stop=True)
    out = Path(tempfile.mkdtemp(prefix="og_db_probe_exe_")) / "selfcheck.json"
    try:
        with out.open("wb") as fh:
            proc = run([str(exe), "--selfcheck"], stdout=fh, stderr=subprocess.DEVNULL, timeout=90)
        raw = out.read_text(encoding="utf-8", errors="replace").strip()
        info = json.loads(raw.splitlines()[-1]) if raw else {}
        code = proc.returncode
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        info, code = {}, type(exc).__name__
    rep.add("exe_selfcheck", code == 0 and bool(info.get("version")),
            f"exit={code} version={info.get('version')} variant={info.get('variant')}")
    blob = exe.read_bytes()  # the PYZ table of contents keeps module names in plain text
    missing = [m for m in BUNDLED_MODULES if m.encode() not in blob]
    rep.add("exe_modules", not missing, f"missing={missing}")


# ------------------------------------------------------------------------------------------- gui modes
class Walker:
    def __init__(self, rep: Report, profile: Path, *, visible: bool) -> None:
        from PySide6.QtWidgets import QApplication

        self.rep, self.profile = rep, profile
        self.app = QApplication.instance() or QApplication([])
        if not visible:
            from PySide6.QtGui import QFontDatabase

            for name in ("msyh.ttc", "seguisym.ttf"):
                QFontDatabase.addApplicationFont(str(Path("C:/Windows/Fonts") / name))
        self.studio = None
        self.page = None
        self.titles: list[str] = []
        self.player_window = None

    def wait(self, cond, timeout: float) -> bool:
        return wait_until(cond, timeout, self.app.processEvents)

    def settle(self, seconds: float) -> None:
        self.wait(lambda: False, seconds)

    # ---- shell
    def build_shell(self) -> None:
        from cozone.core import settings
        from cozone.core.logsetup import setup_logging
        from cozone.gui.studio import page_live
        from cozone.gui.studio.window import StudioWindow

        setup_logging()
        page_live.probe_channels = lambda *a, **kw: []  # unrelated workspaces stay offline
        opts = settings.Settings(out_dir=str(self.profile / "downloads"))
        opts.check_updates = opts.health_probe = False
        self.studio = StudioWindow(opts)
        cinema = getattr(self.studio, "page_cinema", None)
        if cinema is not None:
            cinema._init_load_timer.stop()
        self.studio.resize(1400, 900)
        self.studio.show()
        self.settle(0.3)
        self.rep.add("setup", True, "real StudioWindow")

    def portal(self):
        from cozone.gui.studio.db_portal import _find_live_portal

        return _find_live_portal(self.studio)

    def open_by_four_clicks(self) -> bool:
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest

        btn = self.studio.omnibar.help_btn
        for _ in range(4):
            QTest.mouseClick(btn, Qt.LeftButton)
            self.app.processEvents()
        return self.wait(lambda: self.portal() is not None, 3)

    def open_portal(self) -> None:
        self.rep.add("four_click_entry", self.open_by_four_clicks(), "4 clicks on the help button", stop=True)
        from PySide6.QtWidgets import QWidget

        portal = self.portal()
        ok = self.wait(lambda: portal.findChild(QWidget, "dbJavdbSection") is not None, 5)
        self.page = portal.findChild(QWidget, "dbJavdbSection")
        ok = ok and self.wait(lambda: visible_in_window(self.page), 2)
        self.rep.add("portal_open", ok, "section mounted and visible", stop=True)

    # ---- catalog
    @property
    def stage(self):
        return self.page._controller.cinema_stage

    def items(self) -> list:
        return [i for i in self.stage.grid_model._items if i.key != "__skeleton__"]

    def wait_items(self, timeout: float = 20) -> list:
        self.wait(lambda: not self.stage._loading, timeout)
        return self.items()

    def check_catalog(self) -> None:
        self.wait(lambda: bool(self.items()), 25)
        items = self.items()
        self.titles = [i.title for i in items]
        good = [i for i in items if i.vod_id and i.title and i.poster_url]
        self.rep.add("catalog", bool(items) and len(good) == len(items), f"{len(good)}/{len(items)} complete entries",
                     stop=True)
        cache = self.stage._poster_cache
        ok = self.wait(lambda: any(cache.get(i.poster_url) is not None for i in items[:12]), 25)
        self.rep.add("posters", ok, f"{sum(cache.get(i.poster_url) is not None for i in items[:12])}/12 decoded")

    def panel_open(self) -> bool:
        return self.page.panel_state != "closed" and self.page._detail_page is not None

    def click_cover(self, row: int = 0):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest

        grid = self.stage.grid_view
        self.stage.ensure_visible(self.items()[row].vod_id)
        self.settle(0.1)
        want = self.items()[row].vod_id
        rect = grid.visualRect(self.stage.grid_model.index(row, 0))
        QTest.mouseClick(grid.viewport(), Qt.LeftButton, Qt.NoModifier, rect.center())
        ok = self.wait(lambda: self.panel_open() and str(self.page._detail_page.movie_id) == want, 1.0)
        return self.page._detail_page if ok else None

    def check_geometry(self, detail) -> None:
        self.settle(0.1)
        wall = self.stage
        ratio = fill_ratio((1, detail.height()), (1, self.page.height()))
        ok = (visible_in_window(detail) and detail.width() >= MIN_PANE and ratio >= 0.6
              and wall.isVisible() and wall.width() >= MIN_PANE)
        self.rep.add("detail_geometry", ok, f"panel {detail.width()}x{detail.height()} ({ratio:.2f} of the height), "
                                            f"wall {wall.width()}, state {self.page.panel_state}")

    def go_back(self) -> bool:
        from PySide6.QtWidgets import QPushButton

        page = self.page._detail_page
        close = next((b for b in page.findChildren(QPushButton) if "关闭" in (b.accessibleName() or b.toolTip())
                      and visible_in_window(b)), None)
        if close is None:
            return False
        close.click()
        return self.wait(lambda: not self.panel_open(), 2)

    # ---- anonymous
    def anonymous(self) -> None:
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QPushButton

        rep = self.rep
        self.open_portal()
        self.check_catalog()
        detail = self.click_cover()
        rep.add("cover_click", detail is not None, "real mouse click -> detail view", stop=True)
        self.check_geometry(detail)
        self.wait(lambda: detail.state != "loading", 25)
        rep.add("detail_state", detail.state == "error" and detail.error_kind == "unauth",
                f"state={detail.state} kind={detail.error_kind}")
        label = detail._error_text
        rep.add("detail_text_visible", bool(label.text().strip()) and visible_in_window(label), label.text())
        login = [b for b in detail.findChildren(QPushButton) if "登录" in b.text() and visible_in_window(b)]
        rep.add("detail_login_button", bool(login), [b.objectName() for b in login])
        again = self.click_cover(1)
        rep.add("wall_clickable", again is not None and again is not detail, "second cover clicked beside the open panel")
        page = self.page
        page._detail_page.request_expand.emit(True)
        self.settle(0.2)
        full = page.panel_state == "full" and not self.stage.isVisible()
        page._detail_page.setFocus()
        QTest.keyClick(page._detail_page, Qt.Key_Escape)
        self.settle(0.2)
        side = page.panel_state == "side" and self.stage.isVisible()
        rep.add("expand_levels", full and side, f"full={full} back to side={side}")
        QTest.keyClick(page._detail_page, Qt.Key_Escape)
        rep.add("esc_back", self.wait(lambda: not self.panel_open(), 2) and self.portal() is not None,
                "Esc -> catalog, portal still open")
        rep.add("button_back", self.click_cover(1) is not None and self.go_back(), "close button")
        self.check_player_window()
        self.check_exits()
        self.check_traces()

    def check_player_window(self) -> None:
        """The real player window decodes a public test stream (not a catalog title): pixels, not status text."""
        from cozone.core.javdb_models import JavdbDetailResult, JavdbPageState

        ctrl = self.page._controller
        item = self.items()[0]
        ctrl._handoff_stream_to_player(PUBLIC_TEST_STREAM, False,
                                       captured_detail=JavdbDetailResult(state=JavdbPageState.OK, item=item))
        win = ctrl.player_window
        self.wait(self.playing, 30)
        self.settle(2.5)
        sink = win.player.video_sink()
        image = sink.videoFrame().toImage() if sink is not None else None
        spread = 0
        if image is not None and not image.isNull():
            values = [image.pixelColor(x, y).lightness() for x in range(0, image.width(), 40)
                      for y in range(0, image.height(), 40)]
            spread = max(values) - min(values)
        self.rep.add("player_window", self.playing() and win.isVisible() and win.isWindow() and spread > 20,
                     f"{win.width()}x{win.height()} top-level={win.isWindow()} lightness spread {spread} "
                     f"title={win.windowTitle()!r}")
        self.player_window = win

    def check_traces(self) -> None:
        """Default settings: no image, no history and no film title may reach the disk."""
        titles = [t for t in self.titles if len(t) >= 6]
        bad = []
        for f in self.profile.rglob("*"):
            if not f.is_file() or "QtWebEngine" in f.parts or f.stat().st_size > 20_000_000:
                continue
            if f.suffix.lower() in (".img", ".jpg", ".jpeg", ".png", ".webp") or f.name == "db_bookmarks.json":
                bad.append(f.name)
                continue
            try:
                raw = f.read_bytes()
            except OSError:
                continue
            if any(t.encode("utf-8") in raw for t in titles):
                bad.append(f"title in {f.name}")
        self.rep.add("no_disk_traces", not bad, bad[:6] or f"{len(titles)} titles checked")

    def check_exits(self) -> None:
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest

        def restored() -> bool:
            central = self.studio._central
            return self.wait(lambda: self.portal() is None, 3) and central.isVisible()

        QTest.keyClick(self.portal(), Qt.Key_Escape)
        self.rep.add("exit_esc", restored(), "Esc on the portal")
        try:
            gone = not self.player_window.isVisible() and not self.player_window.player.is_playing()
        except RuntimeError:  # already deleted
            gone = True
        self.rep.add("player_closed_on_exit", gone, "player window closed with the portal")
        for step, leave in (("exit_button", lambda: self.portal().portal_bar.exit_btn.click()),
                            ("exit_host_switch", lambda: self.studio.switch_workspace("live"))):
            self.settle(1.2)  # veil + four-click window
            if self.portal() is None and not self.open_by_four_clicks():
                self.rep.add(step, False, "portal could not be reopened")
                continue
            self.settle(0.5)
            leave()
            self.rep.add(step, restored(), "main window restored")

    # ---- logged in
    def status_text(self) -> str:
        from PySide6.QtWidgets import QLabel

        return " | ".join(w.text() for w in self.page.findChildren(QLabel) if w.text() and visible_in_window(w))

    def playing(self) -> bool:
        snap = self.page._controller.player_host.evidence_snapshot()
        return bool(snap.first_frame_observed and snap.clock_advances >= 2)

    def interactive(self, shape_out: Path | None) -> None:
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QPushButton, QWidget

        from cozone.core.db_diag import describe_shape
        from cozone.core.javdb_api import extract_play_source_ids

        rep = self.rep
        self.open_portal()
        self.check_catalog()
        ctrl = self.page._controller
        print("请在弹出的登录框里自行输入账号登录（探针不读取输入内容）…", file=sys.stderr, flush=True)

        def _give_up() -> None:
            if ctrl._login_dialog is not None:
                ctrl._login_dialog.reject()

        QTimer.singleShot(300_000, _give_up)
        ctrl._open_login_dialog()  # modal until the user is done
        rep.add("login", ctrl.session_store.has_api_token(), "token present", stop=True)
        self.wait_items()
        detail = self.click_cover()
        rep.add("cover_click", detail is not None, "", stop=True)
        rep.add("detail_loading_visible", self.wait(
            lambda: detail.state != "loading" or visible_in_window(detail), 3), detail.state)
        self.wait(lambda: detail.state == "content", 15)
        rep.add("detail_content", detail.state == "content", f"state={detail.state} kind={detail.error_kind}",
                stop=True)
        self.check_geometry(detail)
        for key in ("meta", "magnets", "reviews", "lists", "related"):
            detail.set_section_expanded(key, True, animate=False)
        self.wait(lambda: not detail._workers, 25)
        self.settle(0.3)

        def shown(*names) -> bool:
            return any(not w.isHidden() for n in names for w in detail.findChildren(QWidget, n))

        have = {
            "release_date": any(w.text() for w in detail.findChildren(QWidget, "dbDetailRelease")),
            "meta": detail.section("meta").expanded, "gallery": shown("dbDetailThumb"),
            "trailer": shown("dbDetailPreviewBtn"), "reviews": shown("dbDetailReviewItem"),
            "magnets": shown("dbDetailMagnetItem"),
            "related": shown("dbDetailRelatedCard", "dbDetailActorCard", "dbDetailListCard"),
        }
        rep.add("seven_elements", all(have.values()), f"missing={sorted(k for k, v in have.items() if not v)}")

        client, movie_id = ctrl.api_client, str(detail.movie_id)
        shapes: dict = {}
        try:
            payload = client.movie_detail(movie_id)
            shapes["detail"] = describe_shape(payload)
            for sid in extract_play_source_ids(payload)[:4]:
                time.sleep(1)
                try:
                    shapes["play"] = describe_shape(client.play(movie_id, source_id=sid))
                    break
                except Exception as exc:  # noqa: BLE001
                    shapes.setdefault("play_errors", []).append(
                        str(getattr(exc, "action", "") or type(exc).__name__))
        except Exception as exc:  # noqa: BLE001
            shapes["error"] = type(exc).__name__
        if shape_out is not None:
            shape_out.write_text(json.dumps(shapes, ensure_ascii=False, indent=2), encoding="utf-8")

        btn = detail.findChild(QPushButton, "dbDetailPreviewBtn")
        if btn is not None and not btn.isHidden():
            btn.click()
        rep.add("trailer", self.wait(self.playing, 40), self.status_text()[-200:])
        ctrl.player_window.stop_and_close()
        if self.panel_open():
            self.page._close_detail_view()
        pill = self.stage._category_buttons.get("playable")
        if pill is not None:
            pill.click()
        items = self.wait_items()
        rep.add("playable_category", bool(items), f"{len(items)} entries")
        detail = self.click_cover() if items else None
        ok, why = False, "detail not opened"
        if detail is not None and self.wait(lambda: detail.state == "content", 15):
            detail._play_btn.click()
            # a VIP wall with a visible message is a valid outcome: the paywall stays
            self.wait(lambda: self.playing() or "VIP" in self.status_text(), 45)
            playing = self.playing()
            ok = playing or "VIP" in self.status_text()
            why = "playing" if playing else self.status_text()[-200:]
        rep.add("play", ok, why)
        ctrl.player_window.stop_and_close()
        if self.panel_open():
            self.page._close_detail_view()
        number = (items[0].title.split() or [""])[0] if items else ""
        self.stage.search_input.setText(number)
        self.stage._on_search_triggered()
        found = self.wait_items()
        rep.add("search", bool(number) and bool(found), f"{len(found)} results")

    def close(self) -> None:
        from PySide6.QtCore import QCoreApplication, QEvent

        from cozone.gui import qthreads
        from cozone.gui.studio.db_portal import close_portal

        if self.studio is None:
            return
        for step in (lambda: close_portal(self.studio), self.studio.shutdown, self.studio.close,
                     qthreads.cancel_orphans, lambda: qthreads.wait_orphans(5000)):
            try:
                step()
            except Exception as exc:  # noqa: BLE001 - teardown must not mask the result
                print(f"teardown: {type(exc).__name__}", file=sys.stderr)
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        self.app.processEvents()


def _arm_deadline(seconds: float, rep: Report, out: Path) -> threading.Timer:
    def _fire() -> None:
        rep.steps.append({"step": "deadline", "ok": False, "detail": f"{seconds:.0f}s", "t": seconds})
        try:
            rep.write(out)
        finally:
            os._exit(EXIT_CODES["deadline"])

    timer = threading.Timer(seconds, _fire)
    timer.daemon = True
    timer.start()
    return timer


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="real-path probe")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--anonymous", action="store_true", help="default")
    mode.add_argument("--interactive-login", action="store_true")
    mode.add_argument("--exe", type=Path)
    ap.add_argument("--json", type=Path, default=None)
    ap.add_argument("--shape-out", type=Path, default=None)
    ap.add_argument("--deadline", type=float, default=0.0)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    mode = "exe" if args.exe else ("interactive-login" if args.interactive_login else "anonymous")
    rep = Report(mode)
    out = (args.json or Path(tempfile.gettempdir()) / "db_realpath_probe.last.json").resolve()
    shape_out = args.shape_out.resolve() if args.shape_out else None
    timer = _arm_deadline(args.deadline or (900 if args.interactive_login else 240), rep, out)
    walker = None
    try:
        if args.exe:
            probe_exe(args.exe.resolve(), rep)
        else:
            profile = isolate_profile()
            if not args.interactive_login:
                os.environ["QT_QPA_PLATFORM"] = "offscreen"
            sys.path.insert(0, str(ROOT))
            walker = Walker(rep, profile, visible=args.interactive_login)
            walker.build_shell()
            if args.interactive_login:
                walker.interactive(shape_out)
            else:
                walker.anonymous()
    except ProbeStop:
        pass
    except Exception as exc:  # noqa: BLE001
        rep.add("crash", False, f"{type(exc).__name__} at line {exc.__traceback__.tb_lineno}: {str(exc)[:160]}")
    finally:
        if walker is not None:
            walker.close()
        timer.cancel()
        rep.write(out)
    print(json.dumps({"exit_code": rep.exit_code, "json": str(out)}, ensure_ascii=False), flush=True)
    return rep.exit_code


if __name__ == "__main__":
    for _stream in (sys.stdout, sys.stderr):
        _stream.reconfigure(encoding="utf-8", errors="replace")
    _code = main()
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(_code)  # daemon network threads must not delay the verdict
