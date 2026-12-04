"""Noninteractive installed-EXE checks; never sends mail or calls external APIs."""
import json
import logging
import os
import sys
from pathlib import Path
import tempfile


def run():
    from app.version import BUILD_ID, __version__
    from app.config import get_data_dir
    from app.db.schema import schema_is_current
    from app.documents.contract_pack import TEMPLATES, fill_template
    from app.documents import upl_paper, pel_paper, pel_z
    from app.documents.print_renderer import paint_overlay
    from app.invoices.fa3_builder import _schema
    from app.invoices.invoice_preview import invoice_attachment_font, write_invoice_pdf
    from pypdf import PdfReader
    output = Path(os.environ.get('BIO_SMOKE_OUTPUT') or get_data_dir() / 'logs' / 'release-smoke.json')
    output.parent.mkdir(parents=True, exist_ok=True)
    result = {'version': __version__, 'build_id': BUILD_ID, 'checks': []}
    try:
        from openpyxl.compat import numbers
        from importlib.util import find_spec
        if find_spec('numpy') is not None:
            raise RuntimeError('Unexpected bundled NumPy; rebuild from packaging/biuro.spec')
        if not numbers.NUMERIC_TYPES:
            raise RuntimeError('openpyxl numeric compatibility types are unavailable')
        result['checks'].append('openpyxl_without_numpy')
        from app.worker_setup_ui import ConnectionDialog, WorkerSetupWindow
        from app.worker_install_ui import WorkerInstallDialog
        from app.key_setup_ui import KeySetupDialog
        from app.admin.settings.platnik_settings import PlatnikSettings
        from app.accounting.holiday_ui import ContributionHolidays
        from app.email.reminder_ui import ManualReminderController
        from app.integrations.platnik.holiday_tracking import save_field
        if not all((ConnectionDialog, WorkerSetupWindow, WorkerInstallDialog, KeySetupDialog, PlatnikSettings, ContributionHolidays, ManualReminderController, save_field)):
            raise RuntimeError('Missing worker setup modules')
        result['checks'].append('worker_setup_modules')
        if sys.platform == 'win32':
            from pywinauto import Application, Desktop
            from pywinauto.controls.uiawrapper import UIAWrapper
            from win32ts import WTSQuerySessionInformation

            if not all((Application, Desktop, UIAWrapper, WTSQuerySessionInformation)):
                raise RuntimeError('Missing Płatnik GUI automation modules')
            result['checks'].append('platnik_gui_automation')
            from app.integrations.enova.odbc_support import load_odbc
            load_odbc()
            result['checks'].append('enova_odbc_module')
            if os.environ.get('BIO_SMOKE_REQUIRE_SQL_DRIVER') == '1':
                from app.integrations.enova.odbc_support import resolve_driver
                resolve_driver({}, load_odbc())
                result['checks'].append('enova_native_odbc_driver')
        if not schema_is_current():
            raise RuntimeError('Database migration is required')
        result['checks'].append('schema')
        _schema()
        result['checks'].append('offline_fa3')
        for module, pages in ((upl_paper, 2), (pel_paper, 3), (pel_z, 3)):
            if len(PdfReader(module.TEMPLATE).pages) != pages:
                raise RuntimeError('Missing or invalid bundled form: ' + module.TEMPLATE.name)
        result['checks'].append('government_templates')
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            fill_template('00_framework', {'name': 'Żółć & Example', 'agreement_date': '06.11.2026'}, path / 'contract.docx')
            result['checks'].append('docxtpl')
            label, amount = 'Zażółć gęślą jaźń', '123,45 zł'
            write_invoice_pdf(path / 'invoice.pdf', f'<p><b>{label}</b> {amount}</p>',
                              font_family=invoice_attachment_font(), required_text=(label, amount))
            paint_overlay([{'size': (595,842), 'text': [(50,700,'Próba pełnomocnictwa',400)]}], path / 'overlay.pdf')
            if not PdfReader(path / 'overlay.pdf').pages:
                raise RuntimeError('Overlay PDF is empty')
            result['checks'].append('qt_vector_pdf')
        from google.oauth2.credentials import Credentials
        from google_auth_oauthlib.flow import InstalledAppFlow
        from stdnum.pl import nip
        if not nip.is_valid('9240000010') or not Credentials or not InstalledAppFlow or not TEMPLATES.is_dir():
            raise RuntimeError('Missing bundled dependencies')
        if os.name == 'nt':
            from winrt.windows.ui.notifications import ToastNotificationManager
            from app.integrations.platnik.gui_menu_text import menu_ocr

            if not ToastNotificationManager:
                raise RuntimeError('WinRT import failed')
            result['checks'].append('winrt')
            with menu_ocr() as engine:
                if engine.GetInitLanguagesAsString() != 'pol':
                    raise RuntimeError('Płatnik menu OCR language model failed to load')
            result['checks'].append('platnik_menu_ocr')
        result['ok'] = True
        return 0
    except Exception:
        result['ok'] = False
        logging.getLogger(__name__).exception('release_smoke failed')
        return 1
    finally:
        output.write_text(json.dumps(result, indent=2), encoding='utf-8')
