"""Isolated unit tests for macOS QtMultimedia backend probing, PySide6 rthook paths, and JavDB playback error state."""
from __future__ import annotations

import os
from pathlib import Path
import sys
import types

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
RTHOOK_PATH = REPO_ROOT / "pyi_hooks" / "rthooks" / "pyi_rth_pyside6_og.py"

MACOS_FFMPEG_DYLIB_FILES = (
    "libavcodec.61.dylib",
    "libavformat.61.dylib",
    "libavutil.59.dylib",
    "libswresample.5.dylib",
    "libswscale.8.dylib",
)


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _install_fake_pyside6(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    pyside_dir = tmp_path / "PySide6"
    pyside_dir.mkdir(parents=True, exist_ok=True)
    (pyside_dir / "__init__.py").write_text("", encoding="utf-8")

    fake_pkg = types.ModuleType("PySide6")
    fake_pkg.__file__ = str(pyside_dir / "__init__.py")
    fake_pkg.__path__ = [str(pyside_dir)]
    fake_mm = types.ModuleType("PySide6.QtMultimedia")
    fake_mmw = types.ModuleType("PySide6.QtMultimediaWidgets")
    fake_pkg.QtMultimedia = fake_mm
    fake_pkg.QtMultimediaWidgets = fake_mmw

    monkeypatch.setitem(sys.modules, "PySide6", fake_pkg)
    monkeypatch.setitem(sys.modules, "PySide6.QtMultimedia", fake_mm)
    monkeypatch.setitem(sys.modules, "PySide6.QtMultimediaWidgets", fake_mmw)
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path / "meipass"), raising=False)
    return pyside_dir


def test_probe_multimedia_macos_ffmpeg_requires_plugin_and_all_five_dylibs(tmp_path, monkeypatch):
    from cozone.__main__ import _probe_multimedia

    pyside_dir = _install_fake_pyside6(monkeypatch, tmp_path)
    plugins_dir = pyside_dir / "Qt" / "plugins" / "multimedia"
    libs_dir = pyside_dir / "Qt" / "lib"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    libs_dir.mkdir(parents=True, exist_ok=True)

    (plugins_dir / "libffmpegmediaplugin.dylib").write_bytes(b"")
    for name in MACOS_FFMPEG_DYLIB_FILES:
        (libs_dir / name).write_bytes(b"")

    assert _probe_multimedia() == "ffmpeg"


def test_probe_multimedia_macos_missing_one_ffmpeg_dylib_returns_none(tmp_path, monkeypatch):
    from cozone.__main__ import _probe_multimedia

    pyside_dir = _install_fake_pyside6(monkeypatch, tmp_path)
    plugins_dir = pyside_dir / "Qt" / "plugins" / "multimedia"
    libs_dir = pyside_dir / "Qt" / "lib"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    libs_dir.mkdir(parents=True, exist_ok=True)

    (plugins_dir / "libffmpegmediaplugin.dylib").write_bytes(b"")
    for name in MACOS_FFMPEG_DYLIB_FILES[:-1]:
        (libs_dir / name).write_bytes(b"")

    assert _probe_multimedia() is None


def test_probe_multimedia_macos_darwin_plugin_only(tmp_path, monkeypatch):
    from cozone.__main__ import _probe_multimedia

    pyside_dir = _install_fake_pyside6(monkeypatch, tmp_path)
    plugins_dir = pyside_dir / "Qt" / "plugins" / "multimedia"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    (plugins_dir / "libdarwinmediaplugin.dylib").write_bytes(b"")

    assert _probe_multimedia() == "darwin"


@pytest.mark.parametrize(
    ("platform_name", "is_bundle", "expected_plugin_suffix", "unexpected_plugin_suffix"),
    [
        ("darwin", False, "PySide6/Qt/plugins", None),
        ("darwin", True, "PySide6/Qt/plugins", None),
        ("win32", False, "PySide6/plugins", "PySide6/Qt/plugins"),
    ],
)
def test_rthook_pyside6_sets_platform_plugin_paths(
    tmp_path,
    monkeypatch,
    platform_name: str,
    is_bundle: bool,
    expected_plugin_suffix: str,
    unexpected_plugin_suffix: str | None,
):
    meipass = tmp_path / "Contents" / "Frameworks"
    meipass.mkdir(parents=True, exist_ok=True)

    prepend_calls: list[tuple[str, str]] = []
    single_calls: list[str] = []
    conf_calls: list[tuple[str, str]] = []

    fake_utils = types.ModuleType("_pyi_rth_utils")
    fake_utils.is_macos_app_bundle = is_bundle
    fake_utils.prepend_path_to_environment_variable = lambda path, var: prepend_calls.append((path, var))

    fake_qt = types.ModuleType("_pyi_rth_utils.qt")
    fake_qt.ensure_single_qt_bindings_package = lambda pkg: single_calls.append(pkg)
    fake_qt.create_embedded_qt_conf = lambda pkg, qt_path: conf_calls.append((pkg, qt_path))
    fake_utils.qt = fake_qt

    monkeypatch.setitem(sys.modules, "_pyi_rth_utils", fake_utils)
    monkeypatch.setitem(sys.modules, "_pyi_rth_utils.qt", fake_qt)
    monkeypatch.setattr(sys, "_MEIPASS", str(meipass), raising=False)
    monkeypatch.setattr(sys, "platform", platform_name)
    monkeypatch.setattr(sys, "argv", ["COZONE"])
    monkeypatch.delenv("QT_PLUGIN_PATH", raising=False)
    monkeypatch.delenv("QML2_IMPORT_PATH", raising=False)

    source = RTHOOK_PATH.read_text(encoding="utf-8")
    exec(compile(source, str(RTHOOK_PATH), "exec"), {})

    norm_plugin_path = os.environ["QT_PLUGIN_PATH"].replace("\\", "/")
    assert norm_plugin_path.endswith(expected_plugin_suffix)
    if unexpected_plugin_suffix is not None:
        assert not norm_plugin_path.endswith(unexpected_plugin_suffix)
    assert single_calls == ["PySide6"]
    assert len(conf_calls) == 1 and conf_calls[0][0] == "PySide6"
    assert conf_calls[0][1].replace("\\", "/").endswith(
        "PySide6/Qt" if platform_name == "darwin" else "PySide6"
    )


def test_javdb_player_host_play_episode_false_reports_unsupported_not_network_error(
    qapp,
    tmp_path,
    monkeypatch,
):
    from PySide6.QtCore import QCoreApplication, QEvent

    from cozone.core import settings
    from cozone.core.cinema_models import CinemaItem
    from cozone.core.javdb_models import JavdbPageState, JavdbStreamCandidate
    from cozone.gui.studio.javdb_player_host import JavdbPlayerHost

    monkeypatch.setattr(settings, "app_dir", lambda: tmp_path)

    host = JavdbPlayerHost(lambda: "")
    try:
        classified: list[tuple[str, str]] = []
        host.playback_error_classified.connect(lambda code, msg: classified.append((code, msg)))
        monkeypatch.setattr(host.player, "play_episode", lambda *a, **kw: False)

        item = CinemaItem(
            key="javdb:CodecFail1",
            title="CODEC-001 Playback Init Failure",
            source_id="javdb",
            source_name="JavDB",
            detail_url="https://javdb.com/v/CodecFail1",
        )
        cand = JavdbStreamCandidate(
            url="https://cdn.example/stream.m3u8",
            label="正片",
            kind="full",
            mime="application/vnd.apple.mpegurl",
        )

        started = host.play_candidate(item, cand)
        qapp.processEvents()

        assert started is False
        assert len(classified) == 1
        state_code, display_msg = classified[0]
        assert state_code == JavdbPageState.UNSUPPORTED_DRM_OR_CODEC.value
        assert state_code != JavdbPageState.NETWORK_ERROR.value
        assert "网络请求失败，请检查代理或网络连接" not in display_msg
        assert "网络请求失败，请检查代理或网络连接" not in host._notice_lbl.text()
        assert "网络请求失败，请检查代理或网络连接" not in host.evidence_snapshot().last_error
    finally:
        host.shutdown()
        host.close()
        host.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        qapp.processEvents()
