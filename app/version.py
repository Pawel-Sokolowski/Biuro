from pathlib import Path
import re
import subprocess

_APP_DIR = Path(__file__).resolve().parent
__version__ = (_APP_DIR / 'VERSION').read_text(encoding='utf-8').strip()


def _read_build_id():
    try:
        value = (_APP_DIR / 'BUILD_ID').read_text(encoding='ascii').strip()
    except FileNotFoundError:
        try:
            result = subprocess.run(
                ['git', 'rev-parse', '--short=12', 'HEAD'], cwd=_APP_DIR.parent,
                capture_output=True, text=True, timeout=2, check=True,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            )
            value = result.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return 'local'
    return value if re.fullmatch(r'[0-9a-f]{12,40}', value) else 'local'


BUILD_ID = _read_build_id()
