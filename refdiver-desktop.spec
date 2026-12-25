# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for the refdiver desktop app. Onedir, no installer, no signing.

Build with ``build_desktop.ps1`` (Windows) or ``build_desktop.sh`` (Linux and macOS). They run
``pyinstaller refdiver-desktop.spec`` with the work folder ``build/`` and the output folder
``dist/``; nothing is written inside ``refdiver/``.

Two executables share one set of libraries in ``dist/refdiver/``:

* ``refdiver`` (``refdiver.exe`` on Windows)  windowed (no console): what the shortcut or the
  app bundle starts.
* ``refdiver-console`` (``refdiver-console.exe``)  the same code with a console: for the smoke
  test (``--no-window`` prints its URL on stdout), for ``refdiver-console ocr ...`` and other
  sub-commands, and for reading start-up errors.

Both start ``packaging/entry_desktop.py`` (desktop app unless a sub-command is given).

On macOS the same files are also wrapped in ``dist/refdiver.app`` (unsigned and not
notarised; Gatekeeper asks for a confirmation on first start).

No icon file is required. If ``packaging/refdiver.ico`` (Windows) or ``packaging/refdiver.icns``
(macOS) exists it is used; without it PyInstaller's default icon is used and the tray shows a
generated icon.
"""

import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, collect_submodules

ROOT = Path(SPECPATH)  # noqa: F821  (SPECPATH is defined by PyInstaller)
PACKAGE = ROOT / "refdiver"

WINDOWS = sys.platform == "win32"
MACOS = sys.platform == "darwin"
LINUX = sys.platform.startswith("linux")


def optional_icon(name):
    """Path of ``packaging/<name>`` as a string, or None when that file does not exist."""
    path = ROOT / "packaging" / name
    return str(path) if path.is_file() else None


# --- data files -------------------------------------------------------------------------
# refdiver finds these through the package ``__file__`` (``refdiver/<name>`` in the bundle).
datas = [
    (str(PACKAGE / "templates"), "refdiver/templates"),
    (str(PACKAGE / "static"), "refdiver/static"),
    (str(PACKAGE / "csl"), "refdiver/csl"),
    # Shown on the About page (refdiver/about_ui.py looks for the notices next to the package).
    (str(ROOT / "THIRD_PARTY_NOTICES.md"), "."),
    (str(ROOT / "LICENSE"), "."),
]
# rapidocr_onnxruntime: config.yaml and models/*.onnx next to its modules (OCR silently
# fails without them). citeproc: locale and schema files.
datas += collect_data_files("rapidocr_onnxruntime")
datas += collect_data_files("citeproc")
# pywebview's own PyInstaller hook collects webview/lib (the Microsoft.Web.WebView2 DLLs, used
# on Windows only) and webview/js; asked again here so a missing hook shows up as a build
# difference.
if WINDOWS:
    datas += collect_data_files("webview", subdir="lib")
datas += collect_data_files("webview", subdir="js")
# pypdfium2 (the PDF backend): version.json next to its modules and next to the PDFium
# binary. The PDFium library itself (pypdfium2_raw/pdfium.dll, libpdfium.so or libpdfium.dylib)
# is collected below as a binary.
datas += collect_data_files("pypdfium2")
datas += collect_data_files("pypdfium2_raw")
binaries = collect_dynamic_libs("pypdfium2_raw")

# Licence texts shipped with the app (dist/refdiver/_internal/licenses/<package>/).
# pdfium.dll statically contains several other libraries (FreeType, libjpeg-turbo, OpenJPEG,
# lcms2, ICU, ...); pypdfium2 ships their licence texts in its dist-info, and they must travel
# with the binary. pystray is LGPL-3.0, so its licence texts travel with it too.
import importlib.metadata as _md  # noqa: E402


def _licence_files(dist_name, subpath=""):
    dist = _md.distribution(dist_name)
    base = Path(str(dist.locate_file(f"{dist_name}-{dist.version}.dist-info"))) / subpath
    return base


_pdfium_lic = _licence_files("pypdfium2", "licenses")
assert _pdfium_lic.is_dir(), f"pypdfium2 licence folder missing: {_pdfium_lic}"
datas.append((str(_pdfium_lic), "licenses/pypdfium2"))
_pystray_dist = _licence_files("pystray")
for _name in ("COPYING", "COPYING.LGPL"):
    assert (_pystray_dist / _name).is_file(), f"pystray {_name} missing in {_pystray_dist}"
    datas.append((str(_pystray_dist / _name), "licenses/pystray"))

# --- hidden imports -----------------------------------------------------------------------
# Modules chosen at run time by name (importlib / strings) that static analysis cannot see.
hiddenimports = []
hiddenimports += collect_submodules("uvicorn")  # loops, http/ws protocols, lifespan
hiddenimports += collect_submodules("anyio")  # asyncio backend is imported by name
# The tray and window backends are chosen at run time by platform, so each platform names its
# own (pystray's contributed hook also lists every pystray backend; naming them is a safeguard).
if WINDOWS:
    hiddenimports += [
        # pystray picks its backend at run time (_win32 on Windows).
        "pystray._win32",
        # pywebview WebView2 backend: pythonnet / clr_loader (hooks exist, named for clarity).
        "webview.platforms.edgechromium",
        "webview.platforms.winforms",
        "clr",
        "clr_loader",
        "pythonnet",
    ]
elif MACOS:
    hiddenimports += [
        "pystray._darwin",
        "webview.platforms.cocoa",
    ]
elif LINUX:
    hiddenimports += [
        # pystray tries the AppIndicator, GTK and Xorg backends in turn.
        "pystray._appindicator",
        "pystray._gtk",
        "pystray._xorg",
        "webview.platforms.gtk",
    ]
hiddenimports += [
    "cffi",
    "_cffi_backend",
    # uvicorn auto-detects these.
    "h11",
    "httptools",
    "websockets",
    "multipart",
    "python_multipart",
    # rapidocr_onnxruntime (OCR).
    "rapidocr_onnxruntime",
    "onnxruntime",
    "cv2",
    "pyclipper",
    "shapely",
    "yaml",
    # PDF reading: refdiver.pdfio picks its backend module by name at run time
    # (importlib), so the static analysis does not see it; pypdfium2 and its raw bindings
    # (which load pdfium.dll) are imported by that module.
    "refdiver.pdfio_pdfium",
    "pypdfium2",
    "pypdfium2.raw",
    "pypdfium2_raw",
]

# --- size trim ----------------------------------------------------------------------------
# Things that sit in the build environment but the app never imports at run time.
excludes = [
    "tkinter",
    "_tkinter",
    "matplotlib",
    "pytest",
    "_pytest",
    "iniconfig",
    "pluggy",
    "pip",
    "setuptools",
    "pkg_resources",
    "wheel",
    "PyInstaller",
    "IPython",
    "notebook",
    "pandas",
    "scipy",
    "sympy",
    "torch",
    "tensorflow",
    "PyQt5",
    "PyQt6",
    "PySide2",
    "PySide6",
]
if not LINUX:
    # On Linux the GTK window (gi) and the Xorg tray (Xlib) need them; elsewhere they are noise.
    excludes += ["gi", "Xlib"]



a = Analysis(
    [str(ROOT / "packaging" / "entry_desktop.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    # pystray is LGPL-3.0: ship it as plain .py files (dist/refdiver/_internal/pystray/) that
    # the user can replace, not compiled into the executable's archive.
    module_collection_mode={"pystray": "py"},
)
# On Windows, cv2 ships a 29 MB video codec library (VideoCapture / VideoWriter). rapidocr
# only reads still images, and OpenCV loads this DLL lazily, so leaving it out is safe (checked:
# OCR of an image-only PDF gives the same result). Matched by file name so a version bump still
# works; on other systems the name does not occur and nothing is removed.
a.binaries = [
    entry for entry in a.binaries
    if not Path(entry[0]).name.lower().startswith("opencv_videoio_ffmpeg")
]
pyz = PYZ(a.pure)

# Optional: a missing file means no ``icon=`` (PyInstaller then uses its default icon).
if WINDOWS:
    ICON = optional_icon("refdiver.ico")
elif MACOS:
    ICON = optional_icon("refdiver.icns")
else:
    ICON = None  # PyInstaller ignores icons on Linux

exe_windowed = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="refdiver",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    icon=ICON,
)

exe_console = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="refdiver-console",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    icon=ICON,
)

coll = COLLECT(
    exe_windowed,
    exe_console,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="refdiver",
)

if MACOS:
    import re  # noqa: E402

    def _version():
        """``__version__`` from refdiver/__init__.py (as build_installer.ps1 reads it)."""
        init = PACKAGE / "__init__.py"
        if not init.is_file():  # the packaging tests run this spec on a scratch tree
            return "0.0.0"
        match = re.search(r'^__version__\s*=\s*"([^"]+)"', init.read_text(encoding="utf-8"), re.M)
        return match.group(1) if match else "0.0.0"

    VERSION = _version()
    # Ad-hoc signed by PyInstaller only (no Developer ID), not notarised: on first start
    # macOS asks for a confirmation in System Settings > Privacy & Security.
    app = BUNDLE(
        coll,
        name="refdiver.app",
        icon=ICON,
        bundle_identifier="org.refdiver.desktop",
        version=VERSION,
        info_plist={
            "CFBundleName": "refdiver",
            "CFBundleDisplayName": "refdiver",
            "CFBundleShortVersionString": VERSION,
            "CFBundleVersion": VERSION,
            # Render at the display's native resolution.
            "NSHighResolutionCapable": True,
            # The wheels for Apple silicon (onnxruntime, opencv, numpy) need macOS 14 or later.
            "LSMinimumSystemVersion": "14.0",
            "LSApplicationCategoryType": "public.app-category.productivity",
            # The window loads the app's own server on http://127.0.0.1:<port>/.
            "NSAppTransportSecurity": {"NSAllowsLocalNetworking": True},
            # The folder watcher and the server keep working while the window is hidden.
            "NSAppSleepDisabled": True,
            # Asked only if moving a file to the Trash falls back to Finder.
            "NSAppleEventsUsageDescription":
                "refdiver asks Finder to move removed duplicate files to the Trash.",
        },
    )
