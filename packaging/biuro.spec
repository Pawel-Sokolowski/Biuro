# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path
from runpy import run_path
from PyInstaller.config import CONF
from PyInstaller.utils.hooks import collect_all, collect_data_files, collect_dynamic_libs, collect_submodules, copy_metadata
from PyInstaller.utils.hooks import collect_delvewheel_libs_directory

# Hidden imports alone only produce warnings when a dependency is missing.
# Stop the build instead of producing an executable without the bank parser.
try:
    import mt940
    if not callable(getattr(mt940, "parse", None)):
        raise ImportError("The installed mt940 module has no parse() function")
except ImportError as exc:
    raise SystemExit(
        "MT940 parser unavailable. Use the build interpreter to run: "
        "python -m pip install -r requirements.txt"
    ) from exc

try:
    import qrcode.image.pil
    import lxml.etree
    import docx
    import pypdf
    import pyzipper
    import Cryptodome.Cipher.AES
except ImportError as exc:
    raise SystemExit(
        "Invoice/contract PDF dependencies unavailable. Run: "
        "python -m pip install -r requirements.txt"
    ) from exc

def runtime_module(name):
    return not any(part in {'test', 'tests', 'examples', 'benchmarks'} for part in name.split('.'))


SPEC_DIR = Path(SPEC).resolve().parent
ROOT = SPEC_DIR.parent if SPEC_DIR.name.casefold() == "packaging" else SPEC_DIR
APP = ROOT / "app"
APP_VERSION = (APP / "VERSION").read_text(encoding="utf-8").strip()
build_id_file = Path(CONF['workpath']) / 'BUILD_ID'
build_id_file.parent.mkdir(parents=True, exist_ok=True)
build_id_file.write_text(run_path(str(APP / 'version.py'))['BUILD_ID'] + '\n', encoding='ascii')
# The installer, application and Windows EXE resource share one version source.
version_resource = None
import sys
if sys.platform == "win32":
    from PyInstaller.utils.win32.versioninfo import (VSVersionInfo, FixedFileInfo,
        StringFileInfo, StringTable, StringStruct, VarFileInfo, VarStruct)
    version_tuple = tuple(int(part) for part in APP_VERSION.split("."))
    version_tuple = (version_tuple + (0, 0, 0, 0))[:4]
    version_resource = VSVersionInfo(
        ffi=FixedFileInfo(filevers=version_tuple, prodvers=version_tuple,
                          mask=0x3f, flags=0, OS=0x40004, fileType=1, subtype=0, date=(0, 0)),
        kids=[StringFileInfo([StringTable("041504B0", [
            StringStruct("FileDescription", "Biuro — program i worker"),
            StringStruct("FileVersion", APP_VERSION), StringStruct("ProductVersion", APP_VERSION),
            StringStruct("ProductName", "Biuro"), StringStruct("OriginalFilename", "Biuro.exe")])]),
            VarFileInfo([VarStruct("Translation", [0x0415, 1200])])])

datas = [
    (str(ROOT / 'docs' / 'enova'), 'docs/enova'),
    (str(ROOT / 'docs' / 'platnik'), 'docs/platnik'),
    (str(APP / "icons"), "app/icons"),
    (str(APP / "documents" / "templates"), "app/documents/templates"),
    (str(APP / "db" / "migrations"), "app/db/migrations"),
    (str(APP / "invoices" / "schemas"), "app/invoices/schemas"),
    (str(build_id_file), "app"),
]
# Offscreen Qt on Windows cannot depend on the desktop user's fonts.
invoice_fonts = APP / "invoices" / "fonts"
for filename in ("LiberationSans-Regular.ttf", "LiberationSans-Bold.ttf", "OFL-Liberation.txt"):
    source = invoice_fonts / filename
    if not source.is_file():
        raise SystemExit(f"Missing invoice PDF resource: {source}")
    datas.append((str(source), "app/invoices/fonts"))
CALDAV_PACKAGES = ["caldav", "icalendar", "recurring_ical_events", "niquests", "lxml", "tzdata"]
for pkg in CALDAV_PACKAGES:
    datas += collect_data_files(pkg)
# psycopg 3 + wbudowana libpq (psycopg_binary) - bez tego aplikacja nie polaczy sie z PostgreSQL
binaries = []
# QtCore depends on the MSVC runtime, including MSVCP140_1 which can be
# present on CI but absent on a clean worker machine. Ship these app-local
# rather than relying on a globally installed Visual C++ redistributable.
if sys.platform == "win32":
    import os
    import PyQt6
    import tesserocr

    datas, binaries = collect_delvewheel_libs_directory("tesserocr", datas=datas, binaries=binaries)
    datas += copy_metadata("tesserocr")
    qt_bin = Path(PyQt6.__file__).resolve().parent / "Qt6" / "bin"
    system32 = Path(os.environ["SystemRoot"]) / "System32"
    for dll in ("msvcp140.dll", "msvcp140_1.dll", "msvcp140_2.dll",
                "vcruntime140.dll", "vcruntime140_1.dll", "concrt140.dll"):
        source = next((directory / dll for directory in (qt_bin, system32)
                       if (directory / dll).is_file()), None)
        if source is None:
            raise SystemExit(f"Missing Qt MSVC dependency: {dll}. Install the x64 Visual C++ runtime on the build machine.")
        binaries.append((str(source), "."))
# Include Playwright driver, but use the server-installed Edge/Chrome (no browser download).
pw_datas, pw_binaries, pw_hidden = collect_all("playwright")
datas += pw_datas
binaries += pw_binaries
mt940_datas, mt940_binaries, mt940_hidden = collect_all("mt940")
datas += mt940_datas
datas += copy_metadata("mt-940")
binaries += mt940_binaries
PSYCOPG_HIDDEN = []
pkg_datas, pkg_binaries, pkg_hidden = collect_all("psycopg")
datas += pkg_datas
binaries += pkg_binaries
PSYCOPG_HIDDEN += pkg_hidden
# psycopg_binary nie daje sie zaimportowac samodzielnie (collect_all by zawiodl) - zbieramy go recznie
import importlib.util
binaries += collect_dynamic_libs("psycopg_binary")
datas += collect_data_files("psycopg_binary", include_py_files=True)
_binary_spec = importlib.util.find_spec("psycopg_binary")
if _binary_spec and _binary_spec.submodule_search_locations:
    _libs_dir = Path(list(_binary_spec.submodule_search_locations)[0]).parent / "psycopg_binary.libs"
    if _libs_dir.is_dir():
        binaries += [(str(p), "psycopg_binary.libs") for p in _libs_dir.glob("*.dll")]
PSYCOPG_HIDDEN += ["psycopg_binary", "psycopg_binary._psycopg", "psycopg_binary.pq", "psycopg_binary.version"]
# Sekrety (.env) nie sa dolaczane do instalatora - patrz .env.example.

a = Analysis(
    [str(ROOT / "main.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas + [(str(ROOT / 'app' / 'VERSION'), 'app')],
    hiddenimports=[
        *collect_submodules("app", filter=runtime_module),
        *mt940_hidden,
        *pw_hidden,
        # Explicit entry points for a desktop-only or worker-only installation.
        "app.worker_setup_ui",
        "app.worker_install_ui",
        "app.key_setup_ui",
        "app.services.worker_setup",
        "app.services.worker_windows",
        "app.integrations.platnik.holidays",
        "app.integrations.platnik.holiday_query",
        "app.integrations.platnik.holiday_tracking",
        "app.accounting.holiday_ui",
        "app.admin.settings.platnik_settings",
        # The interactive Płatnik agent runs from this same EXE (Biuro.exe --platnik-agent),
        # so its GUI-automation dependencies must be inside the frozen build.
        "app.integrations.platnik.gui_agent",
        "app.integrations.platnik.gui_desktop",
        "app.integrations.platnik.gui_evidence",
        "pywinauto",
        "pywinauto.controls.hwndwrapper",
        "pywinauto.controls.uiawrapper",
        "pywinauto.controls.uia_controls",
        "pywinauto.win32_hooks",
        "comtypes",
        "comtypes.client",
        "comtypes.gen",
        "win32ts",
        "win32api",
        "win32con",
        "win32gui",
        "win32process",
        "app.services.manual_reminders",
        "app.email.reminder_ui",
        "encodings.utf_8_sig",
        "encodings.cp1250",
        "encodings.iso8859_2",
        "encodings.cp852",
        *PSYCOPG_HIDDEN,
        "psycopg_pool",
        "pyodbc",
        "imapclient.imap_utf7",
        *collect_submodules('google.auth', filter=runtime_module),
        *collect_submodules('google.oauth2', filter=runtime_module),
        *collect_submodules('google_auth_oauthlib', filter=runtime_module),
        *collect_submodules('docxtpl', filter=runtime_module),
        *collect_submodules('stdnum.pl'),
        "sqlalchemy.dialects.postgresql.psycopg",
        *[m for pkg in CALDAV_PACKAGES
          for m in collect_submodules(
              pkg, filter=lambda name: runtime_module(name) and not name.startswith(("caldav.jmap", "niquests.extensions.pyodide")))],
        "PyQt6.QtCharts",
        "PyQt6.QtCore",
        "PyQt6.QtWebEngineCore",
        "PyQt6.QtWebEngineWidgets",
        "openpyxl",
        "winrt.windows.ui.notifications",
        "winrt.windows.data.xml.dom",
        "winrt.windows.storage.streams",
        "winrt.windows.ui.notifications.management",
        "winrt.windows.foundation",
        "winrt.windows.foundation.collections",
        "bcrypt",
        "cryptography",
        "requests",
        "pyzipper",
        "Cryptodome.Cipher.AES",
        "dotenv",
        "xlsxwriter",
        "dateutil",
        "qrcode.image.pil",
        "PIL.PngImagePlugin",
        "imaplib",
        "smtplib",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # numpy jest opcjonalny dla openpyxl i psycopg, a w aplikacji nieuzywany. Polowicznie
    # skopiowany (same rozszerzenia bez numpy/__init__.py albo kopia dla innej wersji
    # Pythona) sprawia, ze `import numpy` sie udaje, ale nie ma atrybutow i openpyxl
    # pada w compat/numbers.py na numpy.short. Wykluczenie zostawia czysty ImportError.
    excludes=["numpy"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    name="Biuro",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    # Keep Chromium's Qt WebEngine helper process and libraries untouched.
    upx=False,
    console=False,
    version=version_resource,
    exclude_binaries=True,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="Biuro",
)
