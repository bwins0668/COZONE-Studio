# PyInstaller spec — one-folder build (workers re-launch the same exe, so onefile would be slow).
# Build with:  powershell -File build.ps1            (full + lite)
#              powershell -File build.ps1 -Lite      (lite only: no QtWebEngine / built-in login browser)
# The variant is selected with the OG_LITE environment variable (set by build.ps1).
import importlib.metadata
import os
import re
import subprocess
import sys
import sysconfig
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules, copy_metadata
from PyInstaller.utils.win32.versioninfo import (FixedFileInfo, StringFileInfo, StringStruct, StringTable,
                                                 VarFileInfo, VarStruct, VSVersionInfo)

LITE = os.environ.get("OG_LITE") == "1"
HERE = Path(SPECPATH)
sys.path.insert(0, str(HERE / "tools"))
from v026_native_assets import is_pinned_runtime_binary, packaging_inputs
# v0.11 in-app video playback (大图浏览): QtMultimedia + QtMultimediaWidgets in both variants, with ONE media
# backend.  "ffmpeg" (default): Qt's FFmpeg plugin + avcodec/avformat/avutil/swresample/swscale, about +20.4 MB
# unpacked / ~+9 MB zipped, plays H.264 and H.265 everywhere.  "windows": Media Foundation only, ~+0.3 MB, but
# H.265 then needs the HEVC extension from the Microsoft Store.  QtMultimedia / MultimediaWidgets themselves add
# ~2.2 MB (~0.9 MB zipped).  They link Core / Gui / Network / Widgets only (no OpenGL: the lite build is fine).
MEDIA_BACKEND = os.environ.get("OG_MEDIA_BACKEND", "ffmpeg").strip().lower()
if MEDIA_BACKEND not in ("ffmpeg", "windows"):
    raise SystemExit(f"OG_MEDIA_BACKEND must be 'ffmpeg' or 'windows', not {MEDIA_BACKEND!r}")

# ---- version resource (Explorer "Details" tab) from the single source of truth cozone/__init__.py
_m = re.search(r'__version__\s*=\s*"([^"]+)"', (HERE / "cozone" / "__init__.py").read_text("utf-8-sig"))
VERSION = _m.group(1) if _m else "0.0.0"
_nums = [int(x) for x in re.findall(r"\d+", VERSION)][:4]
_nums += [0] * (4 - len(_nums))
_variant = "精简版" if LITE else "完整版"
version_info = VSVersionInfo(
    ffi=FixedFileInfo(filevers=tuple(_nums), prodvers=tuple(_nums), mask=0x3F, flags=0x0, OS=0x40004,
                      fileType=0x1, subtype=0x0, date=(0, 0)),
    kids=[
        StringFileInfo([StringTable("040904B0", [
            StringStruct("CompanyName", "COZONE"),
            StringStruct("FileDescription", f"COZONE 在线影院与全平台媒体工作台（{_variant}）"),
            StringStruct("FileVersion", VERSION),
            StringStruct("InternalName", "COZONE"),
            StringStruct("LegalCopyright", "GPL-2.0 (bundles gallery-dl, yt-dlp, PySide6, ffmpeg, libtorrent, Mihomo GPL-3.0)"),
            StringStruct("OriginalFilename", "COZONE.exe"),
            StringStruct("ProductName", "COZONE" + (" Lite" if LITE else "")),
            StringStruct("ProductVersion", VERSION),
        ])]),
        VarFileInfo([VarStruct("Translation", [1033, 1200])]),
    ],
)

# v0.44+ / v1.0.0: BT is variant-gated; legacy pre-Studio MainWindow shell, mw_* mixins and MainWindow-only
# dialogs/widgets are retired from shipped bundles (kept in source repo for legacy contract tests, excluded from
# frozen COZONE.exe for faster boot & smaller PYZ; guarded by tests/test_v100_win_bundle_slim.py).
RETIRED_UI_MODULES = (
    "cozone.gui.main_window",
    "cozone.gui.mw_bulk",
    "cozone.gui.mw_collections",
    "cozone.gui.mw_dialogs",
    "cozone.gui.mw_layout",
    "cozone.gui.mw_media",
    "cozone.gui.mw_safety",
    "cozone.gui.mw_selfcheck",
    "cozone.gui.mw_subscriptions",
    "cozone.gui.mw_tasks",
    "cozone.gui.mw_tray",
    "cozone.gui.bulk_dialog",
    "cozone.gui.facets",
    "cozone.gui.input_details",
    "cozone.gui.input_experience",
    "cozone.gui.maintenance_dialog",
    "cozone.gui.notice_bar",
    "cozone.gui.notice_details",
    "cozone.gui.queue_control_controller",
    "cozone.gui.receipt_details",
    "cozone.gui.status_strip",
    "cozone.gui.subscription_update_controller",
    "cozone.gui.subscription_update_dialog",
    "cozone.gui.subscriptions_dialog",
    "cozone.gui.workspace_shell",
    "cozone.gui.capture_guide",
    "cozone.gui.input_controller",
)
# Verified unreachable dead modules (zero runtime reachability from run_cozone.py / __main__ / app.py / studio/**;
# kept in source repo for legacy unit tests, excluded from shipped PYZ).
DEAD_RUNTIME_MODULES = (
    "cozone.core.shuge_provider",
    "cozone.core.run_summary",
    "cozone.core.subscription_updates",
    "cozone.core.onboarding",
    "cozone.core.podcast_rss",
    "cozone.core.site_session_base",
    "cozone.engines.secp256k1",
    "cozone.db_module",
    "cozone.gui.media_capabilities_dialog",
    "cozone.gui.cookie_dialog",
    "cozone.gui.collection_table_model",
    "cozone.gui.mw_input",
)
# Build/dev tooling and CLI/updater entrypoints never needed in frozen COZONE.exe.
# Filtering yt_dlp.__pyinstaller stops collect_submodules("yt_dlp") from pulling 60+ PyInstaller/pefile/packaging modules.
# Note: yt_dlp.update is intentionally KEPT because yt_dlp/__init__.py & YoutubeDL.py import it unconditionally at top level.
DEV_TOOL_EXCLUDES = (
    "PyInstaller",
    "pefile",
    "packaging",
    "altgraph",
    "win32ctypes",
    "ordlookup",
    "yt_dlp.__pyinstaller",
    "yt_dlp.__main__",
    "gallery_dl.update",
    "gallery_dl.__main__",
)
# v1.5.0: Live runtime modules explicitly protected from accidental pruning/exclusion
# (in-process 64x64 SSRF-pinned pooled HTTP transport & zero-reparenting 5-mode video viewport).
# Synchronized 1:1 with COZONE-macos.spec and cozone/core/app_slimmer.py.
PROTECTED_LIVE_RUNTIME_MODULES = (
    "cozone.core.public_pooled_http",
    "cozone.gui.studio.video_viewport",
)


def _module_source_exists(root: Path, dotted: str) -> bool:
    parts = [p for p in dotted.split(".") if p]
    if not parts:
        return False
    return (
        root.joinpath(*parts).with_suffix(".py").is_file()
        or root.joinpath(*parts, "__init__.py").is_file()
    )


BT_MODULES = ("cozone.engines.bt_engine", "cozone.engines.bt_session")
BT_EXCLUDES = ("libtorrent", *BT_MODULES) if LITE else ()
BUNDLE_EXCLUDES = (*BT_EXCLUDES, *RETIRED_UI_MODULES, *DEAD_RUNTIME_MODULES, *DEV_TOOL_EXCLUDES)
_protected_in_bundle_excludes = [
    mod for mod in PROTECTED_LIVE_RUNTIME_MODULES
    if any(mod == old or mod.startswith(old + ".") or old.startswith(mod + ".") for old in BUNDLE_EXCLUDES)
]
if _protected_in_bundle_excludes:
    raise SystemExit(
        f"COZONE.spec: protected live runtime module(s) cannot appear in BUNDLE_EXCLUDES: "
        f"{_protected_in_bundle_excludes}"
    )
hidden = [name for name in (collect_submodules("gallery_dl") + collect_submodules("yt_dlp")
          + collect_submodules("cozone"))
          if not any(name == old or name.startswith(old + ".") for old in BUNDLE_EXCLUDES)]
_present_protected_live = tuple(
    mod for mod in PROTECTED_LIVE_RUNTIME_MODULES if _module_source_exists(HERE, mod)
)
for _mod in _present_protected_live:
    if _mod not in hidden:
        hidden.append(_mod)
datas = collect_data_files("imageio_ffmpeg", include_py_files=False) + [
    ("assets/cozone.png", "assets"),
    ("assets/cozone.ico", "assets"),
]
datas.append(("cozone/resources/support-summary.json", "cozone/resources"))
if (HERE / "cozone/resources/builtin_ebook_sources.json").is_file():
    datas.append(("cozone/resources/builtin_ebook_sources.json", "cozone/resources"))
if (HERE / "cozone/resources/p5_cover_mask.bin").is_file():
    datas.append(("cozone/resources/p5_cover_mask.bin", "cozone/resources"))
if (HERE / "cozone/resources/famelack_catalog.json.xz").is_file():
    datas.append(("cozone/resources/famelack_catalog.json.xz", "cozone/resources"))
elif (HERE / "cozone/resources/famelack_catalog.json.gz").is_file():
    datas.append(("cozone/resources/famelack_catalog.json.gz", "cozone/resources"))
# Full and lite share audited runtime assets; the native source ZIP is a separate deliverable.
datas += packaging_inputs(HERE)

# Variant marker read by ``COZONE.exe --selfcheck`` (cozone/__main__.py): lands in _internal/.
# ``workpath`` is PyInstaller's per-spec work dir (already created, wiped by --clean).
_marker = Path(workpath) / "cozone_variant.txt"
_marker.write_text("lite" if LITE else "full", encoding="utf-8")
datas.append((str(_marker), "."))

# ---- v0.14 native parts, both variants (requirements.native.lock.txt, installed by build.ps1)
# * deno: the JS runtime yt-dlp solves YouTube's challenges with -> _internal\deno\deno.exe + VERSION (what
#   engines/js_runtime and --selfcheck read); a plain copy of the wheel's binary, its version checked here
# * yt-dlp-ejs: yt-dlp's own PyInstaller hook collects its .js files once the package is installed
# Their dist-info (versions for --selfcheck, licence files) comes along.
NATIVE = ("deno", "yt-dlp-ejs")


def _deno():
    exe = Path(sysconfig.get_path("scripts")) / "deno.exe"
    if not exe.is_file():
        raise SystemExit(f"deno is not installed in the build venv ({exe}): "
                         "pip install -r requirements.native.lock.txt")
    want = importlib.metadata.version("deno")
    env = dict(os.environ, DENO_NO_UPDATE_CHECK="1")
    out = subprocess.run([str(exe), "--version"], capture_output=True, text=True, timeout=120, env=env).stdout
    got = re.search(r"deno (\d+\.\d+\.\d+)", out or "")
    if not got or got.group(1) != want:
        raise SystemExit(f"{exe} reports {out.strip()[:80]!r}, the deno wheel says {want}")
    return exe, want


for _project in NATIVE:
    try:
        importlib.metadata.version(_project)
    except importlib.metadata.PackageNotFoundError as _e:
        raise SystemExit(f"{_project} is not installed in the build venv: "
                         "pip install -r requirements.native.lock.txt") from _e
DENO_EXE, DENO_VERSION = _deno()
_deno_dir = Path(workpath) / "deno"  # noqa: F821  (PyInstaller's global, as above)
_deno_dir.mkdir(parents=True, exist_ok=True)
(_deno_dir / "VERSION").write_text(DENO_VERSION, encoding="utf-8")
datas += [(str(DENO_EXE), "deno"), (str(_deno_dir / "VERSION"), "deno")]
for _project in NATIVE:
    datas += copy_metadata(_project)
hidden += ["yt_dlp_ejs", "yt_dlp_ejs.yt.solver"]
# v0.81: requests' SOCKS transport for the opt-in live proxy (imported lazily in cinema_proxy).
hidden += ["socks"]

# v0.44: the built-in BT native binding, full variant only (requirements.native.lock.txt, installed by build.ps1).
# Its package is one compiled __init__ .pyd; the hidden import pulls it in, the dist-info travels for --selfcheck.
if not LITE:
    try:
        importlib.metadata.version("libtorrent")
    except importlib.metadata.PackageNotFoundError as _e:
        raise SystemExit("libtorrent is not installed in the build venv: "
                         "pip install -r requirements.native.lock.txt") from _e
    hidden += ["libtorrent"]
    datas += copy_metadata("libtorrent")

# v1.6.0 F02: unused stdlib & POSIX-only modules verified to have zero runtime imports in cozone/.
UNUSED_STDLIB_POSIX_EXCLUDES = (
    "xmlrpc",
    "curses",
    "wsgiref",
    "cProfile",
    "profile",
    "pstats",
    "timeit",
    "trace",
    "tabnanny",
    "symtable",
    "modulefinder",
    "mailbox",
    "pydoc_data",
    "turtle",
    "turtledemo",
    "multiprocessing.popen_fork",
    "multiprocessing.popen_forkserver",
    "multiprocessing.popen_spawn_posix",
    "multiprocessing.forkserver",
    "multiprocessing.resource_sharer",
    "asyncio.unix_events",
)

# Qt modules the app never imports (both variants).  QtWebEngineWidgets does not need QML/Quick
# (only QtWebEngineQuick does), so the whole Quick/Qml stack is dropped from the full build too.
excludes = ["tkinter", "matplotlib", "PySide6.Qt3DCore", "PySide6.Qt3DRender", "PySide6.Qt3DAnimation",
            "PySide6.Qt3DExtras", "PySide6.Qt3DInput", "PySide6.Qt3DLogic", "PySide6.QtCharts",
            "PySide6.QtDataVisualization", "PySide6.QtGraphs",          # (v0.11: QtMultimedia(Widgets) are used)
            "PySide6.QtQuick3D", "PySide6.QtBluetooth", "PySide6.QtSensors", "PySide6.QtSerialPort",
            "PySide6.QtSerialBus", "PySide6.QtDesigner", "PySide6.QtQuick", "PySide6.QtQuickWidgets",
            "PySide6.QtQuickControls2", "PySide6.QtQml", "PySide6.QtPositioning", "PySide6.QtLocation",
            "PySide6.QtWebEngineQuick", "PySide6.QtWebSockets",
            "PySide6.QtWebView", "PySide6.QtRemoteObjects", "PySide6.QtScxml", "PySide6.QtStateMachine",
            "PySide6.QtSql", "PySide6.QtTest", "PySide6.QtTextToSpeech", "PySide6.QtNfc", "PySide6.QtHelp",
            "PySide6.QtHttpServer", "PySide6.QtSpatialAudio", "PySide6.QtUiTools", "PySide6.QtXml",
            "PySide6.QtConcurrent", "PySide6.QtDBus", "PySide6.QtNetworkAuth", "PySide6.QtSvgWidgets",
            "PySide6.QtOpenGLWidgets", "setuptools", "pkg_resources", "pydoc", "doctest",
            "idlelib", "lib2to3", "ensurepip", "venv",
            *UNUSED_STDLIB_POSIX_EXCLUDES,
            *BUNDLE_EXCLUDES]
if LITE:
    # no built-in login browser / no Chromium: ~340 MB smaller.  QtPrintSupport is only here because
    # PySide6.QtWebEngineWidgets imports it at Python level (the full build must therefore keep it).
    excludes += ["PySide6.QtWebEngineWidgets", "PySide6.QtWebEngineCore", "PySide6.QtWebChannel",
                 "PySide6.QtOpenGL", "PySide6.QtPrintSupport"]

_protected_in_excludes = [
    mod for mod in PROTECTED_LIVE_RUNTIME_MODULES
    if any(mod == old or mod.startswith(old + ".") or old.startswith(mod + ".") for old in excludes)
]
if _protected_in_excludes:
    raise SystemExit(
        f"COZONE.spec: protected live runtime module(s) cannot appear in excludes: {_protected_in_excludes}"
    )

a = Analysis(
    ["run_cozone.py"],
    pathex=["."],
    hiddenimports=hidden,
    datas=datas,
    excludes=excludes,
    noarchive=False,
    optimize=2,
    # Resource browser establishes its isolated profile before its deferred Qt bootstrap.
    hookspath=[str(HERE / "pyi_hooks")],
)

_protected_missing = [
    want for want in _present_protected_live
    if not any(entry[0] == want or entry[0].startswith(want + ".") for entry in a.pure)
]
if _protected_missing:
    raise SystemExit(
        f"COZONE.spec: protected live runtime module(s) missing from bundle: {_protected_missing}"
    )

_bt_entries = [entry[0] for entry in [*a.pure, *a.binaries, *a.datas]
               if "libtorrent" in entry[0].lower() or any(entry[0] == old or entry[0].startswith(old + ".")
                                                         for old in BT_MODULES)]
if LITE:
    if _bt_entries:
        raise SystemExit(f"COZONE.spec: retired BT transport was collected into lite: {_bt_entries}")
else:
    # binary destinations use OS separators (libtorrent\__init__.pyd); normalize before matching
    _bt_missing = [want for want in ("libtorrent", *BT_MODULES)
                   if not any(entry.replace("\\", "/") == want
                              or entry.replace("\\", "/").startswith(want + "/")
                              or entry.startswith(want + ".") for entry in _bt_entries)]
    if _bt_missing:
        raise SystemExit(f"COZONE.spec: full build is missing the built-in BT transport: {_bt_missing}")

# Qt DLLs / plugins / data the app never loads, dropped from BOTH variants (names are matched as
# lower-case substrings of the destination path).  The full build keeps WebEngine/WebChannel/
# Network/Widgets/Gui/Core/Svg/OpenGL (+ the GL/ANGLE helpers Chromium needs).
COMMON_DROP = (
    "/qml/", "qmltooling", "qt6qml", "qt6quick", "qt6labs", "qt63d", "qt6charts", "qt6graphs",
    "qt6datavisualization", "qt6multimediaquick", "qt6pdfquick", "qt6spatialaudio", "qt6positioning", "qt6location",
    "qt6sensors", "qt6serialport", "qt6serialbus", "qt6scxml", "qt6statemachine", "qt6remoteobjects",
    "qt6test", "qt6texttospeech", "qt6websockets", "qt6webview", "qt6webenginequick", "qt6sql", "qt6nfc",
    "qt6bluetooth", "qt6help", "qt6httpserver", "qt6uitools", "qt6xml", "qt6concurrent", "qt6dbus",
    "qt6networkauth", "qt6svgwidgets", "qt6printsupport", "qt6openglwidgets", "qt6designer", "qt6shadertools",
    "qt6virtualkeyboard", "virtualkeyboard", "qt6exampleicons", "qt6quicktest",
    "/plugins/sqldrivers/", "/plugins/position/", "/plugins/sensors/",
    "/plugins/canbus/", "/plugins/texttospeech/", "/plugins/scenegraph/", "/plugins/qmllint/",
    "/plugins/qmlls/", "/plugins/designer/", "/plugins/assetimporters/", "/plugins/geometryloaders/",
    "/plugins/renderers/", "/plugins/renderplugins/", "/plugins/sceneparsers/", "/plugins/printsupport/",
    "/plugins/webview/", "/plugins/help/", "/plugins/networkinformation/",
    "/plugins/tls/", "/plugins/generic/",
    "/plugins/geoservices/", "/plugins/scxmldatamodel/", "/plugins/vectorimageformats/",
    "/plugins/platforminputcontexts/",
    "pyside6/qml", "pyside6/qtquick", "pyside6/qtqml", "pyside6/qt3d", "pyside6/qtcharts", "pyside6/qtgraphs",
    "pyside6/qtdatavisualization", "pyside6/qtpositioning", "pyside6/qtlocation",
    "pyside6/qtsensors", "pyside6/qtserial", "pyside6/qtscxml", "pyside6/qtstatemachine",
    "pyside6/qtremoteobjects", "pyside6/qttest", "pyside6/qttexttospeech", "pyside6/qtwebsockets",
    "pyside6/qtwebview", "pyside6/qtwebenginequick", "pyside6/qtsql", "pyside6/qtnfc", "pyside6/qtbluetooth",
    "pyside6/qthelp", "pyside6/qthttpserver", "pyside6/qtspatialaudio", "pyside6/qtuitools", "pyside6/qtxml",
    "pyside6/qtconcurrent", "pyside6/qtdbus", "pyside6/qtnetworkauth", "pyside6/qtsvgwidgets",
    "pyside6/qtprintsupport", "pyside6/qtopenglwidgets", "pyside6/qtdesigner", "pyside6/qtasyncio",
    "pyside6/lupdate", "pyside6/qmlls", "pyside6/qmllint", "pyside6/qmlformat", "pyside6/qmlimportscanner",
    "pyside6/qmltyperegistrar", "pyside6/qmlcachegen", "pyside6/qsb", "pyside6/balsam", "pyside6/svgtoqml",
    "pyside6/shadertools", "pyside6/designer", "pyside6/linguist", "pyside6/assistant", "pyside6/uic",
    "pyside6/rcc", "pyside6/qtdiag", "pyside6/qtpaths", "pyside6/qmlplugindump", "pyside6/qmlpreview",
    "pyside6/qmlprofiler", "pyside6/qmlscene", "pyside6/qmltestrunner", "pyside6/qmltime", "pyside6/qmldom",
    "pyside6/qmltc", "pyside6/qml_runtime", "pyside6/pyside6-", "pyside6/windeployqt",
    "pyside6/qmlimportscanner", "pyside6/qdoc", "pyside6/qhelpgenerator",
    "opengl32sw",
)
# binaries / data additionally dropped from the lite variant (QtNetwork is kept: the GUI needs it)
LITE_DROP = ("webengine", "qtwebchannel", "qt6webchannel", "qt6opengl", "d3dcompiler_47", "libegl", "libglesv2",
             "qtwebengine_locales", "qtwebengineprocess")
# the media backend that is NOT used (PyInstaller collects both plugins and the FFmpeg DLLs they link to)
MEDIA_DROP = (("windowsmediaplugin",) if MEDIA_BACKEND == "ffmpeg" else
              ("ffmpegmediaplugin", "avcodec-", "avformat-", "avutil-", "swresample-", "swscale-"))
# Only qtbase_zh_CN.qm is loaded by cozone/gui/app.py (QTranslator); qtwebengine_locales/{en-US,zh-CN}.pak stay below.
KEEP_QM = ("qtbase_zh_cn.qm",)

# Qt DLLs the WebEngine libraries link against (import tables of Qt6WebEngineCore / Qt6WebEngineWidgets /
# Qt6WebChannel, transitively).  Several of them (Qml, Quick, QuickWidgets, Positioning, PrintSupport) are
# modules the app itself never uses and whose *Python* bindings / QML files are rightly dropped above, but
# the DLLs must stay in the full build or ``import PySide6.QtWebEngineWidgets`` fails (DLL load failed) and
# the full build behaves like the lite one (no login browser, no Douyin profiles).  Computed from the
# installed PySide6 at build time (pefile ships with PyInstaller); the literal list is the fallback.
_WEBENGINE_DLLS = {
    "qt6core.dll", "qt6gui.dll", "qt6network.dll", "qt6opengl.dll", "qt6positioning.dll", "qt6printsupport.dll",
    "qt6qml.dll", "qt6qmlmeta.dll", "qt6qmlmodels.dll", "qt6qmlworkerscript.dll", "qt6quick.dll",
    "qt6quickwidgets.dll", "qt6webchannel.dll", "qt6webenginecore.dll", "qt6webenginewidgets.dll", "qt6widgets.dll",
}


def _webengine_dll_closure():
    try:
        import pefile
        import PySide6
    except Exception:  # noqa: BLE001
        return _WEBENGINE_DLLS
    base = os.path.dirname(PySide6.__file__)
    seen, todo = set(), ["Qt6WebEngineCore.dll", "Qt6WebEngineWidgets.dll", "Qt6WebChannel.dll"]
    while todo:
        n = todo.pop()
        low = n.lower()
        if low in seen or not low.startswith("qt6"):
            continue
        path = os.path.join(base, n)
        if not os.path.exists(path):
            continue
        seen.add(low)
        try:
            pe = pefile.PE(path, fast_load=True)
            pe.parse_data_directories(directories=[pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_IMPORT"]])
            todo += [e.dll.decode() for e in getattr(pe, "DIRECTORY_ENTRY_IMPORT", [])]
        except Exception:  # noqa: BLE001
            pass
    return (seen | _WEBENGINE_DLLS) if seen else _WEBENGINE_DLLS


WEBENGINE_DLLS = set() if LITE else _webengine_dll_closure()


def _keep(entry):
    name = entry[0].replace("\\", "/").lower()
    if not LITE and name.endswith(".dll") and name.rsplit("/", 1)[-1] in WEBENGINE_DLLS:
        return True  # a WebEngine dependency: keep even when its module is otherwise dropped
    if not LITE and "pyside6/qtprintsupport" in name:
        return True  # QtPrintSupport.pyd: imported by PySide6.QtWebEngineWidgets itself
    # Chromium dev-tools & debug snapshot/pak resources (~5 MB) and non-zh/en locales (~100 MB) are never used.
    if "devtools_resources" in name or name.endswith((".debug.pak", ".debug.bin")):
        return False
    # Unused Windows platform, Win11 native style (app enforces Fusion), & legacy imageformat plugins
    if name.endswith((
        "/plugins/platforms/qdirect2d.dll",
        "/plugins/platforms/qminimal.dll",
        "/plugins/platforms/qoffscreen.dll",
        "/plugins/styles/qmodernwindowsstyle.dll",
        "/plugins/imageformats/qtiff.dll",
        "/plugins/imageformats/qicns.dll",
        "/plugins/imageformats/qtga.dll",
        "/plugins/imageformats/qwbmp.dll",
        "/plugins/imageformats/qpdf.dll",
    )):
        return False
    if "/qtwebengine_locales/" in name:
        base = name.rsplit("/", 1)[-1]
        return base in ("en-us.pak", "zh-cn.pak")
    if "/translations/" in name and name.endswith(".qm"):
        base = name.rsplit("/", 1)[-1]
        return base in KEEP_QM
    if any(k in name for k in COMMON_DROP):
        return False
    if any(k in name for k in MEDIA_DROP):
        return False
    if LITE and any(k in name for k in LITE_DROP):
        return False
    # opengl32sw.dll (Mesa software OpenGL, ~20 MB) is dropped via COMMON_DROP: Qt6/Chromium on Windows
    # uses ANGLE (libEGL/libGLESv2/d3dcompiler_47) with D3D11/WARP software fallback instead.
    return True


a.datas = [d for d in a.datas if _keep(d)]
a.binaries = [b for b in a.binaries if _keep(b)]

_MSVC_CRT_NAMES = ("msvcp140.dll", "vcruntime140.dll", "vcruntime140_1.dll")


def _pe_file_version(path: str) -> tuple[int, ...]:
    try:
        import pefile

        res_dir = pefile.DIRECTORY_ENTRY.get("IMAGE_DIRECTORY_ENTRY_RESOURCE")
        if res_dir is None or not os.path.isfile(path):
            return ()
        pe = pefile.PE(path, fast_load=True)
        try:
            pe.parse_data_directories(directories=[res_dir])
            fi = getattr(pe, "VS_FIXEDFILEINFO", None)
            fi = fi[0] if isinstance(fi, list) and fi else fi
            if fi is None:
                return ()
            return (
                fi.FileVersionMS >> 16,
                fi.FileVersionMS & 0xFFFF,
                fi.FileVersionLS >> 16,
                fi.FileVersionLS & 0xFFFF,
            )
        finally:
            if hasattr(pe, "close"):
                pe.close()
    except Exception:  # noqa: BLE001
        return ()


def _dedupe_msvc_crt(binaries):
    """Keep a single newest copy of MSVCP140/VCRUNTIME140/VCRUNTIME140_1 at _internal/ root.

    Eliminates duplicate 14.42/14.44 CRT copies across _internal/, PySide6/, and shiboken6/;
    pyi_rth_pyside6_og.py prepends sys._MEIPASS (_internal/) to PATH so QtWebEngineProcess.exe resolves them too.
    """
    best = {}
    others = []
    for entry in binaries:
        dest_norm = entry[0].replace("\\", "/")
        base_low = dest_norm.rsplit("/", 1)[-1].lower()
        if base_low not in _MSVC_CRT_NAMES:
            others.append(entry)
            continue
        ver = _pe_file_version(str(entry[1]))
        low_path = f"/{dest_norm.lower()}"
        tier = 2 if "/pyside6/" in low_path else (1 if "/shiboken6/" in low_path else 0)
        rank = (ver, tier)
        prev = best.get(base_low)
        if prev is None or rank > prev[0]:
            canon_name = dest_norm.rsplit("/", 1)[-1]
            best[base_low] = (rank, (canon_name, *entry[1:]))
    for base_low in _MSVC_CRT_NAMES:
        if base_low in best:
            others.append(best[base_low][1])
    return others


a.binaries = _dedupe_msvc_crt(a.binaries)

# ---- v0.14 DLLs come from where they belong
_PY_ROOTS = [os.path.normcase(os.path.realpath(p)) for p in {sys.prefix, sys.base_prefix}]


def _from_python(src) -> bool:
    """``src`` lies in the build venv or the Python installation (never PATH, Git, System32 ...)."""
    s = os.path.normcase(os.path.realpath(str(src)))
    return any(s.startswith(r + os.sep) for r in _PY_ROOTS)


# Qt's OpenSSL DLLs are no longer bundled: PyInstaller's QtNetwork hook picks libssl-3-x64 / libcrypto-3-x64 from PATH
# (Git for Windows' copies on this machine).  COZONE's Qt never speaks TLS (QLocalServer / QNetworkCookie only;
# QtWebEngine has its own); Python's _ssl / _hashlib keep their libssl-3 / libcrypto-3 from the Python installation.
_QT_SSL = re.compile(r"^lib(ssl|crypto)-\d+(_\d+)?(-x64)?\.dll$")
_dropped = [b[0] for b in a.binaries if _QT_SSL.match(os.path.basename(b[0]).lower()) and not _from_python(b[1])]
a.binaries = [b for b in a.binaries if b[0] not in _dropped]
if _dropped:
    print(f"COZONE.spec: not bundled (OpenSSL from outside Python): {_dropped}")
# every other binary comes from the build venv or the Python installation (never Git for Windows, PATH, System32 ...)
_foreign = [b for b in a.binaries if not _from_python(b[1]) and not is_pinned_runtime_binary(b[1], HERE)]
if _foreign:
    raise SystemExit(f"COZONE.spec: binaries from outside the venv / Python would be bundled: {_foreign[:5]}")

# Deno must only import Windows system libraries; Qt/Python keep their own required runtime DLLs.
_SYSTEM = {"kernel32.dll", "advapi32.dll", "user32.dll", "crypt32.dll", "iphlpapi.dll", "ws2_32.dll", "wsock32.dll",
           "ntdll.dll", "bcrypt.dll", "bcryptprimitives.dll", "shell32.dll", "ole32.dll", "oleaut32.dll", "gdi32.dll",
           "secur32.dll", "dbghelp.dll", "psapi.dll", "userenv.dll", "winmm.dll", "version.dll", "shlwapi.dll",
           "rpcrt4.dll", "setupapi.dll", "combase.dll", "opengl32.dll", "rstrtmgr.dll", "mswsock.dll", "dnsapi.dll",
           "ncrypt.dll", "normaliz.dll", "wldap32.dll", "ucrtbase.dll", "netapi32.dll", "imm32.dll"}


def _is_system(dll: str) -> bool:
    if dll.startswith(("api-ms-win-", "ext-ms-")):
        return True
    return dll in _SYSTEM and os.path.isfile(os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", dll))


def _pe_imports(path):
    import pefile

    pe = pefile.PE(path, fast_load=True)
    pe.parse_data_directories(directories=[pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_IMPORT"],
                                           pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_DELAY_IMPORT"]])
    out = {}
    for e in list(getattr(pe, "DIRECTORY_ENTRY_IMPORT", [])) + list(getattr(pe, "DIRECTORY_ENTRY_DELAY_IMPORT", [])):
        out.setdefault(e.dll.decode("ascii", "replace").lower(), set()).update(
            i.name.decode("ascii", "replace") for i in e.imports if i.name)
    return out






_problems = [
    f"deno.exe imports {dll}" for dll in _pe_imports(str(DENO_EXE)) if not _is_system(dll)]
if _problems:
    raise SystemExit("COZONE.spec: native DLL check failed:\n  " + "\n  ".join(_problems))
print(f"COZONE.spec: native DLL check passed (deno {DENO_VERSION}; "
      f"built-in BT {'excluded (lite)' if LITE else 'bundled (full)'})")

# Note: PyInstaller 6.x PYZ() has no public compression-level kwarg (ZlibArchiveWriter reads
# PYINSTALLER_ZLIB_COMPRESSION_LEVEL at import time before spec execution), so keep standard PYZ(a.pure)
# without monkeypatching private PyInstaller internals.
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, [],
    exclude_binaries=True,
    name="COZONE",
    console=False,
    icon="assets/cozone.ico",
    version=version_info,
)
coll = COLLECT(exe, a.binaries, a.datas, name="COZONE")
