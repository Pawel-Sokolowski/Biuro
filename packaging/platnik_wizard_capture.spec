from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules


ROOT = Path(SPEC).resolve().parent.parent


def runtime_module(name):
    return not any(part in {'test', 'tests', 'examples', 'benchmarks'} for part in name.split('.'))


hiddenimports = [
    *collect_submodules('pywinauto', filter=runtime_module),
    *collect_submodules('comtypes', filter=runtime_module),
    'win32api',
    'win32con',
    'win32gui',
    'win32process',
    'win32ts',
]

a = Analysis(
    [str(ROOT / 'scripts' / 'platnik_wizard_capture.py')],
    pathex=[str(ROOT)],
    binaries=[],
    datas=[],
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['psycopg', 'psycopg_pool'],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='PlatnikWizardCapture',
    console=True,
)
