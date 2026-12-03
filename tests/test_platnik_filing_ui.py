from contextlib import nullcontext
from unittest import TestCase
from unittest.mock import Mock, patch

from PyQt6.QtWidgets import QApplication

from app.accounting.platnik_filing_ui import PlatnikFilingDialog


class PlatnikFilingUiTests(TestCase):
    def setUp(self):
        self.app = QApplication.instance() or QApplication(['biuro-tests'])
        self.sync = Mock()
        self.dialog = PlatnikFilingDialog(self.sync, Mock())
        self.addCleanup(self.dialog.close)

    def activate(self, button):
        with patch.object(self.dialog.runner, 'submit', side_effect=lambda work, done, failed: done(work())), \
             patch('app.accounting.platnik_filing_ui.automation', return_value=nullcontext()), \
             patch('app.accounting.platnik_filing_ui.start') as send:
            button.click()
        send.assert_not_called()
        self.sync.assert_not_called()
        self.assertFalse(self.dialog.running)

    def test_information_button_runs_the_payer_update(self):
        with patch('app.integrations.platnik.gui_information.download_information',
                   return_value='Sprawdź raport aktualizacji w Płatniku.') as download:
            self.activate(self.dialog.information)
        download.assert_called_once_with()
        self.assertEqual(self.dialog.status.text(), 'Sprawdź raport aktualizacji w Płatniku.')

    def test_open_set_requires_a_registered_receipt_for_success(self):
        with patch('app.integrations.platnik.gui_company_receipts.download_open_set_receipt',
                   return_value={'set_number': 42, 'registered': False}) as download:
            self.activate(self.dialog.set_status)
        download.assert_called_once_with()
        self.assertIn('nr 42', self.dialog.status.text())
        self.assertIn('nie zarejestrował potwierdzenia', self.dialog.status.text())
