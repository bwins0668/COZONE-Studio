# COZONE's run-time hook for PySide6 (v0.14), used instead of PyInstaller's pyi_rth_pyside6 through
# COZONE.spec's ``hookspath``.  It makes the same calls of PyInstaller's run-time helpers in the same order (only
# one Qt binding, Qt's plugin / QML paths, the bundle on PATH, Qt's embedded qt.conf), with one difference:
# ``--native-probe`` and ``--media-transport-worker`` keep their console protocols free of Qt initialization.
# The retired BT flag is refused by the entry point. The resource browser defers qt.conf until it establishes its
# owned profile and Chromium flags. Every other process (the GUI, task workers, --selfcheck) starts as before.


def _og_rthook():
    import os
    import sys

    import _pyi_rth_utils
    from _pyi_rth_utils import prepend_path_to_environment_variable
    from _pyi_rth_utils import qt as qt_rth_utils

    is_macos_app_bundle = bool(getattr(_pyi_rth_utils, "is_macos_app_bundle", False))

    qt_rth_utils.ensure_single_qt_bindings_package("PySide6")

    if sys.platform.startswith("win"):
        qt_path = os.path.join(sys._MEIPASS, "PySide6")
    else:
        qt_path = os.path.join(sys._MEIPASS, "PySide6", "Qt")

    os.environ["QT_PLUGIN_PATH"] = os.path.join(qt_path, "plugins")

    if is_macos_app_bundle:
        qt_path_res = os.path.normpath(
            os.path.join(sys._MEIPASS, "..", "Resources", os.path.relpath(qt_path, sys._MEIPASS))
        )
        os.environ["QML2_IMPORT_PATH"] = os.pathsep.join([os.path.join(qt_path_res, "qml"), os.path.join(qt_path, "qml")])
    else:
        os.environ["QML2_IMPORT_PATH"] = os.path.join(qt_path, "qml")

    if sys.platform.startswith("win"):
        prepend_path_to_environment_variable(sys._MEIPASS, "PATH")
    elif sys.platform == "darwin" and not is_macos_app_bundle:
        prepend_path_to_environment_variable(sys._MEIPASS, "DYLD_LIBRARY_PATH")

    if sys.argv[1:2] not in (["--native-probe"], ["--resource-browser"], ["--media-transport-worker"]):
        qt_rth_utils.create_embedded_qt_conf("PySide6", qt_path)


_og_rthook()
del _og_rthook
