# PyInstaller macOS .app bundle spec — one-folder .app bundle (workers re-launch Contents/MacOS/COZONE).
# Build with:  bash scripts/build_macos.sh                 (full + lite .app and .dmg)
#              bash scripts/build_macos.sh --full          (COZONE.app full only)
#              bash scripts/build_macos.sh --lite          (COZONE-Lite.app lite only: no QtWebEngine / BT)
# Variant selection uses OG_LITE=1 (lite) vs OG_LITE=0 (full).
import importlib.metadata
import os
import re
import subprocess
import sys
import sysconfig
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules, copy_metadata

_VARIANT_ENV = (os.environ.get("COZONE_BUILD_VARIANT") or "").strip().lower()
if _VARIANT_ENV and _VARIANT_ENV not in ("full", "lite"):
    raise SystemExit(f"COZONE_BUILD_VARIANT must be 'full' or 'lite', not {_VARIANT_ENV!r}")
_OG_LITE_ENV = os.environ.get("OG_LITE")
if _OG_LITE_ENV is not None and _OG_LITE_ENV.strip() != "":
    LITE = _OG_LITE_ENV.strip() == "1"
elif _VARIANT_ENV:
    LITE = _VARIANT_ENV == "lite"
else:
    LITE = False
TARGET_ARCH = (os.environ.get("OG_MACOS_ARCH") or "").strip() or None
if TARGET_ARCH is not None and TARGET_ARCH not in ("arm64", "x86_64", "universal2"):
    raise SystemExit(f"OG_MACOS_ARCH must be 'arm64', 'x86_64', or 'universal2', not {TARGET_ARCH!r}")

HERE = Path(SPECPATH)  # noqa: F821
sys.path.insert(0, str(HERE / "tools"))
from make_icns import write_icns  # noqa: E402
from v026_native_assets import packaging_inputs  # noqa: E402

MEDIA_BACKEND = os.environ.get("OG_MEDIA_BACKEND", "ffmpeg").strip().lower()
if MEDIA_BACKEND not in ("ffmpeg", "darwin"):
    raise SystemExit(f"OG_MEDIA_BACKEND on macOS must be 'ffmpeg' or 'darwin', not {MEDIA_BACKEND!r}")

# ---- Single source of truth version from cozone/__init__.py
_m = re.search(r'__version__\s*=\s*"([^"]+)"', (HERE / "cozone" / "__init__.py").read_text("utf-8-sig"))
VERSION = _m.group(1) if _m else "0.0.0"
APP_BUNDLE_NAME = "COZONE-Lite.app" if LITE else "COZONE.app"
COLLECT_NAME = "COZONE-Lite" if LITE else "COZONE"

# ---- Generate Apple .icns icon in PyInstaller workpath from assets/cozone.png
_icns_path = write_icns(HERE / "assets" / "cozone.png", Path(workpath) / "cozone.icns")  # noqa: F821

# ---- Variant-gated BT & retired legacy pre-Studio UI modules (exact 27-module sync with COZONE.spec)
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
# Verified unreachable dead modules (exact 12-module sync with COZONE.spec).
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
# Build/dev tooling and CLI/updater entrypoints never needed in frozen COZONE.app.
# Filtering yt_dlp.__pyinstaller prevents collect_submodules("yt_dlp") from pulling PyInstaller/pefile/packaging.
# Note: yt_dlp.update stays because yt_dlp/__init__.py & YoutubeDL.py import it unconditionally at top level.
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
# (exact sync with COZONE.spec and cozone/core/app_slimmer.py).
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
    mod
    for mod in PROTECTED_LIVE_RUNTIME_MODULES
    if any(mod == old or mod.startswith(old + ".") or old.startswith(mod + ".") for old in BUNDLE_EXCLUDES)
]
if _protected_in_bundle_excludes:
    raise SystemExit(
        f"COZONE-macos.spec: protected live runtime module(s) cannot appear in BUNDLE_EXCLUDES: "
        f"{_protected_in_bundle_excludes}"
    )

hidden = [
    name
    for name in (collect_submodules("gallery_dl") + collect_submodules("yt_dlp") + collect_submodules("cozone"))
    if not any(name == old or name.startswith(old + ".") for old in BUNDLE_EXCLUDES)
]
_present_protected_live = tuple(
    mod for mod in PROTECTED_LIVE_RUNTIME_MODULES if _module_source_exists(HERE, mod)
)
for _mod in _present_protected_live:
    if _mod not in hidden:
        hidden.append(_mod)

datas = collect_data_files("imageio_ffmpeg", include_py_files=False) + [
    ("assets/cozone.png", "assets"),
    ("assets/cozone.ico", "assets"),
    (str(_icns_path), "assets"),
    ("cozone/resources/support-summary.json", "cozone/resources"),
]
if (HERE / "cozone/resources/builtin_ebook_sources.json").is_file():
    datas.append(("cozone/resources/builtin_ebook_sources.json", "cozone/resources"))
if (HERE / "cozone/resources/p5_cover_mask.bin").is_file():
    datas.append(("cozone/resources/p5_cover_mask.bin", "cozone/resources"))
if (HERE / "cozone/resources/famelack_catalog.json.xz").is_file():
    datas.append(("cozone/resources/famelack_catalog.json.xz", "cozone/resources"))
elif (HERE / "cozone/resources/famelack_catalog.json.gz").is_file():
    datas.append(("cozone/resources/famelack_catalog.json.gz", "cozone/resources"))
# Include audited cross-platform runtime resources (cozone/resources/*, _vendor/*, notices) while
# omitting Windows-only .exe binaries so macOS codesign --deep --strict stays clean and lean.
datas += [
    item
    for item in packaging_inputs(HERE)
    if not Path(item[0]).name.lower().endswith(".exe")
]

# Variant marker read by `COZONE --selfcheck` (cozone/__main__.py) below sys._MEIPASS.
_marker = Path(workpath) / "cozone_variant.txt"  # noqa: F821
_marker.write_text("lite" if LITE else "full", encoding="utf-8")
datas.append((str(_marker), "."))

# ---- Native YouTube JS challenge solver (deno + yt-dlp-ejs)
NATIVE = ("deno", "yt-dlp-ejs")


def _deno() -> tuple[Path, str]:
    suffix = sysconfig.get_config_var("EXE") or (".exe" if sys.platform == "win32" else "")
    scripts_dir = Path(sysconfig.get_path("scripts"))
    exe = scripts_dir / f"deno{suffix}"
    if not exe.is_file() and suffix:
        exe = scripts_dir / "deno"
    if not exe.is_file():
        raise SystemExit(
            f"deno is not installed in the build venv ({exe}): "
            "pip install --no-deps -r requirements.macos.native.txt"
        )
    want = importlib.metadata.version("deno")
    env = dict(os.environ, DENO_NO_UPDATE_CHECK="1")
    out = subprocess.run([str(exe), "--version"], capture_output=True, text=True, timeout=120, env=env).stdout
    got = re.search(r"deno (\d+\.\d+\.\d+)", out or "")
    if not got or got.group(1) != want:
        raise SystemExit(f"{exe} reports {(out or '').strip()[:80]!r}, deno package metadata expects {want}")
    return exe, want


for _project in NATIVE:
    try:
        importlib.metadata.version(_project)
    except importlib.metadata.PackageNotFoundError as _e:
        raise SystemExit(
            f"{_project} is not installed in the build venv: "
            "pip install --no-deps -r requirements.macos.native.txt"
        ) from _e

DENO_EXE, DENO_VERSION = _deno()
_deno_dir = Path(workpath) / "deno"  # noqa: F821
_deno_dir.mkdir(parents=True, exist_ok=True)
(_deno_dir / "VERSION").write_text(DENO_VERSION, encoding="utf-8")
datas += [(str(DENO_EXE), "deno"), (str(_deno_dir / "VERSION"), "deno")]
for _project in NATIVE:
    datas += copy_metadata(_project)
hidden += ["yt_dlp_ejs", "yt_dlp_ejs.yt.solver", "socks"]

# ---- Built-in BT native binding: bundled in full COZONE.app, excluded in COZONE-Lite.app
if not LITE:
    try:
        importlib.metadata.version("libtorrent")
    except importlib.metadata.PackageNotFoundError as _e:
        raise SystemExit(
            "libtorrent is not installed in the build venv: "
            "pip install --no-deps -r requirements.macos.native.txt"
        ) from _e
    hidden += ["libtorrent"]
    datas += copy_metadata("libtorrent")

excludes = [
    "tkinter",
    "matplotlib",
    "PySide6.Qt3DCore",
    "PySide6.Qt3DRender",
    "PySide6.Qt3DAnimation",
    "PySide6.Qt3DExtras",
    "PySide6.Qt3DInput",
    "PySide6.Qt3DLogic",
    "PySide6.QtCharts",
    "PySide6.QtDataVisualization",
    "PySide6.QtGraphs",
    "PySide6.QtQuick3D",
    "PySide6.QtBluetooth",
    "PySide6.QtSensors",
    "PySide6.QtSerialPort",
    "PySide6.QtSerialBus",
    "PySide6.QtDesigner",
    "PySide6.QtQuick",
    "PySide6.QtQuickWidgets",
    "PySide6.QtQuickControls2",
    "PySide6.QtQml",
    "PySide6.QtPositioning",
    "PySide6.QtLocation",
    "PySide6.QtWebEngineQuick",
    "PySide6.QtWebSockets",
    "PySide6.QtWebView",
    "PySide6.QtRemoteObjects",
    "PySide6.QtScxml",
    "PySide6.QtStateMachine",
    "PySide6.QtSql",
    "PySide6.QtTest",
    "PySide6.QtTextToSpeech",
    "PySide6.QtNfc",
    "PySide6.QtHelp",
    "PySide6.QtHttpServer",
    "PySide6.QtSpatialAudio",
    "PySide6.QtUiTools",
    "PySide6.QtXml",
    "PySide6.QtConcurrent",
    "PySide6.QtDBus",
    "PySide6.QtNetworkAuth",
    "PySide6.QtSvgWidgets",
    "PySide6.QtOpenGLWidgets",
    "setuptools",
    "pkg_resources",
    "pydoc",
    "doctest",
    "idlelib",
    "lib2to3",
    "ensurepip",
    "venv",
    *BUNDLE_EXCLUDES,
]
if LITE:
    excludes += [
        "PySide6.QtWebEngineWidgets",
        "PySide6.QtWebEngineCore",
        "PySide6.QtWebChannel",
        "PySide6.QtOpenGL",
        "PySide6.QtPrintSupport",
    ]

_protected_in_excludes = [
    mod
    for mod in PROTECTED_LIVE_RUNTIME_MODULES
    if any(mod == old or mod.startswith(old + ".") or old.startswith(mod + ".") for old in excludes)
]
if _protected_in_excludes:
    raise SystemExit(
        f"COZONE-macos.spec: protected live runtime module(s) cannot appear in excludes: {_protected_in_excludes}"
    )

a = Analysis(  # noqa: F821
    ["run_cozone.py"],
    pathex=["."],
    hiddenimports=hidden,
    datas=datas,
    excludes=excludes,
    noarchive=False,
    optimize=2,
    hookspath=[str(HERE / "pyi_hooks")],
)

_protected_missing = [
    want
    for want in _present_protected_live
    if not any(entry[0] == want or entry[0].startswith(want + ".") for entry in a.pure)
]
if _protected_missing:
    raise SystemExit(
        f"COZONE-macos.spec: protected live runtime module(s) missing from bundle: {_protected_missing}"
    )

_bt_entries = [
    entry[0]
    for entry in [*a.pure, *a.binaries, *a.datas]
    if "libtorrent" in entry[0].lower()
    or any(entry[0] == old or entry[0].startswith(old + ".") for old in BT_MODULES)
]
if LITE:
    if _bt_entries:
        raise SystemExit(f"COZONE-macos.spec: retired BT transport was collected into lite: {_bt_entries}")
else:
    _bt_missing = [
        want
        for want in ("libtorrent", *BT_MODULES)
        if not any(
            entry.replace("\\", "/") == want
            or entry.replace("\\", "/").startswith(want + "/")
            or entry.startswith(want + ".")
            for entry in _bt_entries
        )
    ]
    if _bt_missing:
        raise SystemExit(f"COZONE-macos.spec: full build is missing the built-in BT transport: {_bt_missing}")

# Frameworks & Qt modules never used by COZONE (WebEngine's C++ framework closure is explicitly preserved below).
COMMON_DROP = (
    "/qml/",
    "qmltooling",
    "qt3d",
    "qtcharts",
    "qtgraphs",
    "qtdatavisualization",
    "qtmultimediaquick",
    "qtspatialaudio",
    "qtlocation",
    "qtsensors",
    "qtserialport",
    "qtserialbus",
    "qtscxml",
    "qtstatemachine",
    "qtremoteobjects",
    "qttest",
    "qttexttospeech",
    "qtwebsockets",
    "qtwebview",
    "qtwebenginequick",
    "qtsql",
    "qtnfc",
    "qtbluetooth",
    "qthelp",
    "qthttpserver",
    "qtuitools",
    "qtxml",
    "qtnetworkauth",
    "qtsvgwidgets",
    "qtopenglwidgets",
    "qtdesigner",
    "qtshadertools",
    "qtvirtualkeyboard",
    "virtualkeyboard",
    "qtexampleicons",
    "qtquicktest",
    "/plugins/sqldrivers/",
    "/plugins/position/",
    "/plugins/sensors/",
    "/plugins/canbus/",
    "/plugins/texttospeech/",
    "/plugins/scenegraph/",
    "/plugins/qmllint/",
    "/plugins/qmlls/",
    "/plugins/designer/",
    "/plugins/assetimporters/",
    "/plugins/geometryloaders/",
    "/plugins/renderers/",
    "/plugins/renderplugins/",
    "/plugins/sceneparsers/",
    "/plugins/printsupport/",
    "/plugins/webview/",
    "/plugins/help/",
    "/plugins/networkinformation/",
    "/plugins/tls/",
    "/plugins/generic/",
    "pyside6/qml",
    "pyside6/qtquick",
    "pyside6/qtqml",
    "pyside6/qt3d",
    "pyside6/qtcharts",
    "pyside6/qtgraphs",
    "pyside6/qtdatavisualization",
    "pyside6/qtpositioning",
    "pyside6/qtlocation",
    "pyside6/qtsensors",
    "pyside6/qtserial",
    "pyside6/qtscxml",
    "pyside6/qtstatemachine",
    "pyside6/qtremoteobjects",
    "pyside6/qttest",
    "pyside6/qttexttospeech",
    "pyside6/qtwebsockets",
    "pyside6/qtwebview",
    "pyside6/qtwebenginequick",
    "pyside6/qtsql",
    "pyside6/qtnfc",
    "pyside6/qtbluetooth",
    "pyside6/qthelp",
    "pyside6/qthttpserver",
    "pyside6/qtspatialaudio",
    "pyside6/qtuitools",
    "pyside6/qtxml",
    "pyside6/qtconcurrent",
    "pyside6/qtdbus",
    "pyside6/qtnetworkauth",
    "pyside6/qtsvgwidgets",
    "pyside6/qtprintsupport",
    "pyside6/qtopenglwidgets",
    "pyside6/qtdesigner",
    "pyside6/qtasyncio",
    "pyside6/lupdate",
    "pyside6/qmlls",
    "pyside6/qmllint",
    "pyside6/qmlformat",
    "pyside6/qmlimportscanner",
    "pyside6/qmltyperegistrar",
    "pyside6/qmlcachegen",
    "pyside6/qsb",
    "pyside6/balsam",
    "pyside6/svgtoqml",
    "pyside6/shadertools",
    "pyside6/designer",
    "pyside6/linguist",
    "pyside6/assistant",
    "pyside6/uic",
    "pyside6/rcc",
    "pyside6/qtdiag",
    "pyside6/qtpaths",
    "pyside6/macdeployqt",
    "pyside6/qdoc",
    "pyside6/qhelpgenerator",
)
LITE_DROP = (
    "webengine",
    "qtwebchannel",
    "qtopengl.framework",
    "qtprintsupport.framework",
    "qtqml",
    "qtquick",
    "qtpositioning",
    "qtwebengine_locales",
    "qtwebengineprocess",
)
# Keep C++ frameworks needed unconditionally on macOS (e.g. QtMultimedia.framework links @rpath/QtConcurrent,
# and native PDFium reader uses QtPdf.framework in both full and lite bundles; QtPdfWidgets is unused).
CORE_KEEP_FRAMEWORKS = (
    "qtconcurrent.framework",
    "qtpdf.framework",
)
# Keep QtWebEngineCore.framework's transitive C++ framework dependencies intact in the full build.
WEBENGINE_KEEP_FRAMEWORKS = (
    "qtwebenginecore.framework",
    "qtwebenginewidgets.framework",
    "qtwebchannel.framework",
    "qtqml.framework",
    "qtqmlmeta.framework",
    "qtqmlmodels.framework",
    "qtqmlworkerscript.framework",
    "qtquick.framework",
    "qtquickwidgets.framework",
    "qtpositioning.framework",
    "qtprintsupport.framework",
    "qtopengl.framework",
    "qtdbus.framework",
    "qtwebengineprocess",
)
# Drop the unused QtMultimedia backend plugin so the selected MEDIA_BACKEND is deterministic at runtime.
MEDIA_DROP = (
    ("darwinmediaplugin",)
    if MEDIA_BACKEND == "ffmpeg"
    else ("ffmpegmediaplugin", "libavcodec.", "libavformat.", "libavutil.", "libswresample.", "libswscale.")
)
KEEP_QM = ("qtbase_zh_cn.qm",)


def _keep(entry) -> bool:
    name = entry[0].replace("\\", "/").lower()
    if any(fw in name for fw in CORE_KEEP_FRAMEWORKS):
        return True
    if not LITE and any(fw in name for fw in WEBENGINE_KEEP_FRAMEWORKS):
        return True
    if not LITE and "pyside6/qtprintsupport" in name:
        return True
    if "devtools_resources" in name or name.endswith((".debug.pak", ".debug.bin", ".dSYM")):
        return False
    # Keep libqcocoa.dylib and libqicns.dylib on macOS; drop unused offscreen/minimal/legacy image plugins.
    if name.endswith((
        "/plugins/platforms/libqminimal.dylib",
        "/plugins/platforms/libqoffscreen.dylib",
        "/plugins/imageformats/libqtiff.dylib",
        "/plugins/imageformats/libqtga.dylib",
        "/plugins/imageformats/libqwbmp.dylib",
        "/plugins/imageformats/libqpdf.dylib",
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
    return True


a.datas = [d for d in a.datas if _keep(d)]
a.binaries = [b for b in a.binaries if _keep(b)]
if hasattr(a, "symlinks"):
    a.symlinks = [s for s in a.symlinks if _keep(s)]


def _check_macos_deno_links(deno_bin: Path) -> None:
    """Verify bundled macOS deno only links Apple system libraries (/usr/lib or /System/Library)."""
    if sys.platform != "darwin":
        return
    proc = subprocess.run(["otool", "-L", str(deno_bin)], capture_output=True, text=True, timeout=30)
    if proc.returncode != 0:
        raise SystemExit(f"COZONE-macos.spec: otool -L failed on {deno_bin}: {proc.stderr.strip()}")
    bad = []
    for line in proc.stdout.splitlines()[1:]:
        dep = line.strip().split(" (", 1)[0].strip()
        if not dep or dep == str(deno_bin) or dep.startswith(("@executable_path/", "@loader_path/", "@rpath/")):
            continue
        if not dep.startswith(("/usr/lib/", "/System/Library/")):
            bad.append(dep)
    if bad:
        raise SystemExit("COZONE-macos.spec: deno links non-system dylibs:\n  " + "\n  ".join(bad))


_check_macos_deno_links(DENO_EXE)
print(
    f"COZONE-macos.spec: checks passed (deno {DENO_VERSION}; app={APP_BUNDLE_NAME}; "
    f"built-in BT {'excluded (lite)' if LITE else 'bundled (full)'})"
)

pyz = PYZ(a.pure)  # noqa: F821
exe = EXE(  # noqa: F821
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="COZONE",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    argv_emulation=False,
    target_arch=TARGET_ARCH,
    icon=str(_icns_path),
)
coll = COLLECT(  # noqa: F821
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name=COLLECT_NAME,
)
app = BUNDLE(  # noqa: F821
    coll,
    name=APP_BUNDLE_NAME,
    icon=str(_icns_path),
    bundle_identifier="com.cozone.desktop",
    version=VERSION,
    info_plist={
        "NSHighResolutionCapable": True,
        "CFBundleShortVersionString": VERSION,
        "CFBundleVersion": VERSION,
        "LSMinimumSystemVersion": "12.0",
        "NSRequiresAquaSystemAppearance": False,
        "CFBundleDisplayName": "COZONE Lite" if LITE else "COZONE",
        "CFBundleName": COLLECT_NAME,
        "NSHumanReadableCopyright": "GPL-2.0 (bundles gallery-dl, yt-dlp, PySide6, ffmpeg, libtorrent)",
    },
)
