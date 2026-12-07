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

    def test_information_batch_keeps_only_remaining_payers_when_resumed(self):
        first = {'nip': '1111111111', 'symbol': 'Fixture A'}
        second = {'nip': '2222222222', 'symbol': 'Fixture B'}
        self.dialog.information_plan = Mock(return_value={'payers': [first, second], 'skipped': {'missing_payer': 1}})
        paused = {'finished': 1, 'not_found': 0, 'unavailable': ['Fixture A'], 'remaining': [second], 'error': None,
                  'message': 'Sprawdź komunikat Płatnika.'}
        finished = {'finished': 1, 'not_found': 0, 'unavailable': ['Fixture B'],
                    'remaining': [], 'error': None, 'message': None}
        with patch('app.integrations.platnik.gui_information.download_all_information',
                   side_effect=[paused, finished]) as download:
            self.activate(self.dialog.all_information)
            self.assertEqual(self.dialog.all_information.text(), 'Wznów pobieranie informacji')
            self.assertIn('Pozostało: 1.', self.dialog.status.text())
            self.activate(self.dialog.all_information)
        self.dialog.information_plan.assert_called_once_with()
        self.assertEqual([call.args[0] for call in download.call_args_list], [[first, second], [second]])
        self.assertIn('płatników: 2.', self.dialog.status.text())
        self.assertIn('Pominięto z powodu danych płatnika: 1.', self.dialog.status.text())
        self.assertIn('Najnowszych danych nie udało się pobrać dla: Fixture A, Fixture B.',
                      self.dialog.status.text())

    def test_information_batch_shows_payer_when_operator_input_is_needed(self):
        payer = {'nip': '1111111111', 'symbol': 'Fixture A'}
        self.dialog.information_plan = Mock(return_value={'payers': [payer], 'skipped': {}})

        def wait_for_operator(payers, *, progress, notice, stop):
            progress(1, len(payers), payer['symbol'])
            notice('Sprawdź otwarty komunikat Płatnika.')
            self.assertIn('Płatnik 1 z 1 · Fixture A.', self.dialog.status.text())
            self.assertIn('Sprawdź otwarty komunikat', self.dialog.status.text())
            self.dialog.stop_information.click()
            self.assertTrue(stop.is_set())
            return {'finished': 0, 'not_found': 0, 'remaining': payers, 'error': None, 'message': ''}

        with patch('app.integrations.platnik.gui_information.download_all_information', side_effect=wait_for_operator):
            self.activate(self.dialog.all_information)
        self.assertEqual(self.dialog.all_information.text(), 'Wznów pobieranie informacji')

    def test_open_set_requires_a_registered_receipt_for_success(self):
        with patch('app.integrations.platnik.gui_company_receipts.download_open_set_receipt',
                   return_value={'set_number': 42, 'registered': False}) as download:
            self.activate(self.dialog.set_status)
        download.assert_called_once_with()
        self.assertIn('nr 42', self.dialog.status.text())
        self.assertIn('nie zarejestrował potwierdzenia', self.dialog.status.text())
