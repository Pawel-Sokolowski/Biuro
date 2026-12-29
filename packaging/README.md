# Windows packaging

For this PyQt6 desktop application, the recommended release format is:

1. **PyInstaller one-folder build** for the executable and its Qt/Python
   dependencies.
2. **Inno Setup** for a normal Windows installer, shortcuts, uninstall support,
   and per-user installation.

From the repository root, create a fresh Windows Python 3.14 environment
(do not reuse a virtual environment created with an older Python):

```powershell
py -3.14 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --require-hashes -r requirements.lock
python -m pip install --require-hashes -r requirements-build.lock
python -m pip check
python -c "import mt940; from importlib.metadata import version; print('mt-940', version('mt-940')); assert callable(mt940.parse)"
python -m PyInstaller --clean --noconfirm packaging\biuro.spec
```

`Biuro.spec` at the repository root is a compatibility entry point to the same
build definition. Do not keep a separate PyInstaller dependency list there.

Run scripts/prepare_odbc_prerequisite.ps1 on Windows before compiling
installer/biuro.iss in Inno Setup. The installer expects the PyInstaller output
in dist/Biuro and the verified MSI in installer/prerequisites.
The installer filename includes the Git build ID. Compare it with the IDs in
the Biuro window title and the worker monitor when checking a rollout.

To prefill the office HTTPS address on new workstations, build the installer
with `DefaultServerUrl`. For example, from the repository root in PowerShell:

```powershell
& 'C:\Program Files (x86)\Inno Setup 6\ISCC.exe' '/DDefaultServerUrl=https://192.0.2.10:8443' installer\biuro.iss
```

Replace the example with the address of the Biuro HTTPS worker. If you use an
IP address, the worker's trusted certificate must list it as an IP Subject
Alternative Name. A successfully used server address takes precedence over
`BIO_SERVER_URL` and the installer's default. On Windows, Biuro can restore
that address after a reinstall from `%LOCALAPPDATA%\Biuro\office-login.ini`.
The file holds the address and the user's HTTP choice.

Use the same Python environment for dependency installation and PyInstaller.
The distribution is named `mt-940`; its Python import is `mt940`. The spec
bundles its submodules, distribution metadata and supported bank-file encodings,
and stops if the parser is unavailable in the build environment.

Before building the installer, run `dist\Biuro\Biuro.exe` and import an ING
statement. Then repeat with the installed application. Keep the entire
`dist\Biuro` directory, including `_internal`; copying only the executable
does not produce a working application.

The application uses PostgreSQL. Configuration (`DB_URL` and the encryption
key) belongs in `%LOCALAPPDATA%\Biuro\.env`, outside the installation directory.
The installer preserves this configuration. After an application update, use
the **Biuro - aktualizacja bazy** shortcut to migrate the database before
logging in. An import failure dialog provides expandable exception details;
copy those details when reporting a failure that persists after rebuilding.

Runtime dependencies are resolved for Python 3.14 across platforms in
`requirements.lock`. Update them deliberately with
`uv pip compile requirements.txt --universal --python-version 3.14 --generate-hashes -o requirements.lock`,
then rerun the full suite before building. The spec includes the Alembic scripts,
psycopg pool, and IMAP UTF-7 codec. Exercise `Biuro.exe --migrate` twice: the second
run must be a no-op. The first Alembic upgrade of an older installation reuses the
frozen accounting bootstrap; subsequent changes belong in new revisions.

## Bundled SQL Server driver

The preparation script downloads the original Microsoft ODBC Driver 18.7.1.1
x64 MSI from its pinned Microsoft download URL. It verifies a valid Microsoft
Corporation Authenticode signature, the exact MSI product version and the x64
architecture. Cached files are checked again and a SHA256 is printed. Do not
substitute unsigned packages or individual DLLs. Generated MSI files are ignored
by Git. Version 18.7 does not require a separate Visual C++ Redistributable.

The x64 Biuro installer bundles the MSI, so end users do not need an internet
connection. When 64-bit Driver 17 or 18 is already registered, installation of
the prerequisite is skipped. Otherwise, the default-selected Enova prerequisite
task launches Microsoft's MSI with administrator elevation. Its interactive
wizard handles Microsoft's licence acceptance. Users may deselect this task
when they do not need Enova or cannot elevate; Biuro remains a per-user install.
The shared ODBC driver is retained when Biuro is uninstalled.

Silent deployment accepts Microsoft's prerequisite licence with
IACCEPTMSODBCSQLLICENSETERMS=YES. Deployment administrators must review those
terms before using silent installation. Cancellation or MSI failure blocks
installation while the prerequisite remains selected. Exit code 3010 prompts
for restart without forcing it; Biuro is not launched before that restart.

GitHub's Windows release job prepares the signed MSI, compiles and installs
the installer, then checks native ODBC detection from the installed executable.

The ENOVA connection dialog also validates named-instance address syntax and
shows SQLSTATE with expandable, password-redacted driver error details. A correct
address does not alone establish TCP reachability, login validity or TLS trust.

## Release payload verification

The Windows spec explicitly bundles the app-local MSVC runtime needed by QtCore.
Inno Setup rejects distributions missing QtCore, the Windows platform plugin or
MSVCP140_1. Windows CI also checks the remaining MSVC DLLs, Qt GUI libraries and
WebEngine helper before running the packaged and installed executable checks.
The completed installer is downloadable as the `Biuro-Windows-installer` Actions
artifact. The installer copies the complete distribution, including `_internal`.

Enova's `Biuro.Ezla.dll` and `Biuro.Ezla.UI.dll` remain in the separate
`Biuro.Ezla-enova-2512.11.13` artifact produced by `enova-addon.yml`. Install both
in the [Enova add-on directory](../addons/enova/README.md) for manual imports.
Private schema exports, server configuration,
credentials and encryption/TLS keys are not release resources. Word/LibreOffice
and Edge/Chrome are external applications used where needed, not bundled runtimes.
