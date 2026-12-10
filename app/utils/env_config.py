"""Konfiguracja środowiska bez dołączania pliku .env do instalatora.

Instalator nie zawiera sekretów. Zainstalowana aplikacja czyta `.env` z folderu
użytkownika (`%LOCALAPPDATA%\\Biuro\\.env`) albo spod pliku .exe. Klucz szyfrowania
haseł jest wspólny dla całego biura i musi zostać jawnie skonfigurowany.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import List

from dotenv import load_dotenv, dotenv_values

KEY_NAME = "BIO_ENCRYPTION_KEY"
PROJECT_ROOT = Path(__file__).resolve().parents[2]


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def user_env_path() -> Path:
    if is_frozen():
        base = Path(os.getenv("LOCALAPPDATA") or Path.home()) / "Biuro"
        base.mkdir(parents=True, exist_ok=True)
        return base / ".env"
    return PROJECT_ROOT / ".env"


def env_search_paths() -> List[Path]:
    paths = [user_env_path()]
    if is_frozen():
        paths.append(Path(sys.executable).resolve().parent / ".env")
    return paths


DEV_ENV_NAME = 'worker.env.dev'
REGISTRY_SETTINGS = ('CEIDG_API_KEY', 'CEIDG_BASE_URL', 'GUS_API_KEY', 'GUS_API_URL')


def dev_env_path() -> Path:
    """Osobna konfiguracja bazy testowej; czytana tylko przy BIO_DEV_DB=1."""
    return PROJECT_ROOT / DEV_ENV_NAME


def active_env_path() -> Path:
    """The key editor must write to the file the running mode actually reads."""
    if os.getenv('BIO_DEV_DB') == '1' and dev_env_path().is_file():
        return dev_env_path()
    if os.getenv('BIO_WORKER_MODE') == '1':
        from app.services.worker_setup import worker_env_path
        path = worker_env_path()
        if path.is_file():
            return path
    return user_env_path()


def load_environment() -> List[Path]:
    """Wczytuje istniejące pliki .env (pierwszy ma pierwszeństwo). Zwraca użyte ścieżki."""
    if os.getenv('BIO_CLIENT_MODE') == '1':
        return []
    loaded = []
    local_key_selected = False
    if os.getenv('BIO_DEV_DB') == '1':
        # Baza testowa na tym komputerze: jej plik wygrywa z produkcyjnym .env/worker.env.
        path = dev_env_path()
        if not path.is_file():
            raise RuntimeError(f'BIO_DEV_DB=1, ale brak pliku {path}. Uruchom scripts/dev_db.py create.')
        load_dotenv(dotenv_path=path, override=True, interpolate=False)
        return [path]
    if os.getenv('BIO_WORKER_MODE') == '1':
        from app.services.worker_setup import worker_env_path
        path = worker_env_path()
        if path.is_file():
            # Dedicated worker configuration must also win over inherited desktop DB_URL.
            load_dotenv(dotenv_path=path, override=True, interpolate=False)
            loaded.append(path)
            for fallback in env_search_paths():
                if fallback.is_file():
                    values = dotenv_values(fallback, interpolate=False)
                    for name in REGISTRY_SETTINGS:
                        if name not in os.environ and values.get(name):
                            os.environ[name] = values[name]
                    loaded.append(fallback)
            return loaded
    for path in env_search_paths():
        if path.is_file():
            load_dotenv(dotenv_path=path, override=False)
            values = dotenv_values(path, interpolate=False)
            if not local_key_selected and values.get('BIO_LOCAL_KEY_OVERRIDE') == '1' and values.get(KEY_NAME):
                # An explicit key import is the user's choice of the primary local key.
                # Preserve normal environment priority for DB_URL and unattended deployments.
                os.environ[KEY_NAME] = values[KEY_NAME]
                local_key_selected = True
            loaded.append(path)
    return loaded


def ensure_encryption_key() -> str:
    """Require an explicitly provisioned deployment key; never invent a PC key."""
    from cryptography.fernet import Fernet
    from app.remote.state import client
    if os.getenv('BIO_CLIENT_MODE') == '1' or client() is not None:
        raise PermissionError('Klucz szyfrowania jest dostępny wyłącznie na serwerze biura.')
    existing = os.environ.get(KEY_NAME)
    if not existing:
        raise ValueError('Brak wspólnego klucza szyfrowania. Otwórz Ustawienia → Klucz szyfrowania i zaimportuj klucz z działającego komputera. Nowe biuro wymaga jednego wspólnego klucza BIO_ENCRYPTION_KEY.')
    try:
        Fernet(existing.encode())
    except (ValueError, TypeError):
        raise ValueError('Nieprawidłowy BIO_ENCRYPTION_KEY. Zaimportuj wspólny klucz biura.') from None
    return existing


def install_encryption_key(key: str) -> None:
    """Persist a locally supplied shared key without changing other settings."""
    from cryptography.fernet import Fernet
    import tempfile
    key = key.strip()
    Fernet(key.encode())
    path = active_env_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    text = path.read_text(encoding='utf-8') if path.exists() else ''
    import re
    lines = [line for line in text.splitlines() if not re.match(r'^\s*(?:export\s+)?(?:' + KEY_NAME + r'|BIO_LOCAL_KEY_OVERRIDE)\s*=', line)]
    lines.append(KEY_NAME + '=' + key)
    lines.append('BIO_LOCAL_KEY_OVERRIDE=1')
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            handle.write('\n'.join(lines) + '\n')
        temporary.chmod(0o600)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    os.environ[KEY_NAME] = key
