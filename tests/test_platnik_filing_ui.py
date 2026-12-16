from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, call, patch

from PyQt6.QtCore import QSettings
from PyQt6.QtWidgets import QApplication

from app.accounting.platnik_filing_ui import PlatnikFilingDialog


class PlatnikFilingUiTests(TestCase):
    def setUp(self):
        self.app = QApplication.instance() or QApplication(['biuro-tests'])
        self.sync = Mock()
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch('app.accounting.platnik_filing_ui.QSettings', side_effect=lambda *_: QSettings(
            str(folder / 'office.ini'), QSettings.Format.IniFormat)))
        self.enterContext(patch('app.accounting.platnik_filing_ui._information_lock'))
        self.reopen()

    def reopen(self, plan=None, scope=('test-office', 1)):
        self.dialog = PlatnikFilingDialog(self.sync, Mock(), information_plan=plan, information_scope=scope)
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

    def test_information_batch_reloads_authorized_payers_and_progress_after_reopening(self):
        first = {'nip': '1111111111', 'symbol': 'Fixture A'}
        second = {'nip': '2222222222', 'symbol': 'Fixture B'}
        third = {'nip': '3333333333', 'symbol': 'Fixture C'}
        plan = Mock(side_effect=[{'payers': [first, second], 'skipped': {}},
                                 {'payers': [first, third], 'skipped': {'missing_payer': 1}}])
        self.dialog.information_plan = plan

        def finish_one(payers, *, record_confirmed, **_):
            record_confirmed(payers[0])
            return {'unavailable': [payer['symbol'] for payer in payers[1:]]}

        with patch('app.integrations.platnik.gui_information.download_all_information',
                   side_effect=finish_one) as download:
            self.activate(self.dialog.all_information)
            self.assertIn('Pozostało: 1.', self.dialog.status.text())
            self.dialog.close()
            self.reopen(plan, scope=('test-office', 2))
            self.assertEqual(self.dialog.all_information.text(), 'Pobierz informacje dla wszystkich płatników')
            self.reopen(plan)
            self.assertEqual(self.dialog.all_information.text(), 'Wznów pobieranie informacji')
            self.activate(self.dialog.all_information)
        self.assertEqual(plan.call_count, 2)
        self.assertEqual([entry.args[0] for entry in download.call_args_list], [[first, second], [third]])
        self.assertIn('płatników: 2.', self.dialog.status.text())
        self.assertIn('Pominięto z powodu danych płatnika: 1.', self.dialog.status.text())
        self.reopen(plan)
        self.assertEqual(self.dialog.all_information.text(), 'Pobierz informacje dla wszystkich płatników')

    def test_information_batch_retries_failed_payers_before_resuming_and_can_start_over(self):
        first = {'nip': '1111111111', 'symbol': 'Fixture A'}
        second = {'nip': '2222222222', 'symbol': 'Fixture B'}
        plan = Mock(return_value={'payers': [first, second], 'skipped': {}})
        self.dialog.information_plan = plan

        def update(payers, *, record_confirmed, **_):
            if first in payers:
                record_confirmed(first)
            return {'unavailable': [second['symbol']]}

        with patch('app.integrations.platnik.gui_information.download_all_information', side_effect=update) as download:
            self.activate(self.dialog.all_information)
            self.activate(self.dialog.all_information)
            self.activate(self.dialog.restart_information)

        self.assertEqual([entry.args[0] for entry in download.call_args_list], [[first, second], [second], [first, second]])

    def test_information_resume_does_not_repeat_the_final_confirmed_payer_after_a_blocked_report(self):
        payer = {'nip': '1111111111', 'symbol': 'Fixture A'}
        plan = Mock(return_value={'payers': [payer], 'skipped': {}})
        self.dialog.information_plan = plan

        def finish_with_open_report(payers, *, record_confirmed, **_):
            record_confirmed(payer)
            return {'interrupted': True, 'message': 'Zamknij raport.'}

        with patch('app.integrations.platnik.gui_information.download_all_information',
                   side_effect=finish_with_open_report) as download:
            self.activate(self.dialog.all_information)
            self.dialog.close()
            self.reopen(plan)
            self.assertEqual(self.dialog.all_information.text(), 'Wznów pobieranie informacji')
            self.activate(self.dialog.all_information)
        download.assert_called_once()
        self.assertEqual(self.dialog.all_information.text(), 'Pobierz informacje dla wszystkich płatników')

    def test_information_batch_shows_payer_when_operator_input_is_needed(self):
        payer = {'nip': '1111111111', 'symbol': 'Fixture A'}
        self.dialog.information_plan = Mock(return_value={'payers': [payer], 'skipped': {}})

        def wait_for_operator(payers, *, progress, notice, stop, record_confirmed):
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

    def test_group_send_runs_group_receipts_and_refreshes_all_company_statuses(self):
        send_session = SimpleNamespace(wizard=SimpleNamespace(first=2, mode='send'))
        receipt_session = SimpleNamespace(wizard=SimpleNamespace(first=2, mode='receipt'))
        with patch.object(self.dialog.runner, 'submit',
                          side_effect=lambda work, done, failed: done(work())), \
             patch('app.accounting.platnik_filing_ui.automation', return_value=nullcontext()), \
             patch('app.accounting.platnik_filing_ui.start',
                   side_effect=[(send_session, None), (receipt_session, None)]) as start, \
             patch.object(self.dialog, '_advance', side_effect=[
                 {'closed': True, 'finished': True},
                 {'closed': True, 'finished': True},
             ]) as advance, \
             patch.object(self.dialog, '_sync') as sync:
            self.dialog.send.click()

        self.assertEqual(start.call_args_list, [call('send'), call('receipt')])
        self.assertEqual(advance.call_args_list, [call(send_session), call(receipt_session)])
        sync.assert_called_once()
        self.assertTrue(sync.call_args.kwargs['all_companies'])
        self.assertIn('Odświeżam statusy wszystkich płatników.', sync.call_args.kwargs['receipt_status'])

    def test_group_send_refreshes_statuses_if_group_receipt_cannot_start(self):
        send_session = SimpleNamespace(wizard=SimpleNamespace(first=2, mode='send'))
        with patch.object(self.dialog.runner, 'submit',
                          side_effect=lambda work, done, failed: done(work())), \
             patch('app.accounting.platnik_filing_ui.automation', return_value=nullcontext()), \
             patch('app.accounting.platnik_filing_ui.start',
                   side_effect=[(send_session, None), ValueError('automatic sending is disabled')]), \
             patch.object(self.dialog, '_advance',
                          return_value={'closed': True, 'finished': True}), \
             patch.object(self.dialog, '_sync') as sync:
            self.dialog.send.click()

        sync.assert_called_once()
        self.assertTrue(sync.call_args.kwargs['all_companies'])
        self.assertIn('automatic sending is disabled', sync.call_args.kwargs['receipt_status'])

    def test_resuming_group_send_starts_group_receipt_after_send_completes(self):
        send_session = SimpleNamespace(wizard=SimpleNamespace(first=2, mode='send'))
        receipt_session = SimpleNamespace(wizard=SimpleNamespace(first=2, mode='receipt'))
        with patch.object(self.dialog.runner, 'submit',
                          side_effect=lambda work, done, failed: done(work())), \
             patch('app.accounting.platnik_filing_ui.automation', return_value=nullcontext()), \
             patch('app.accounting.platnik_filing_ui.start',
                   side_effect=[(send_session, None), (receipt_session, None)]) as start, \
             patch.object(self.dialog, '_advance', side_effect=[
                 {'closed': False, 'message': 'Sprawdź komunikat Płatnika.'},
                 {'closed': True, 'finished': True},
                 {'closed': True, 'finished': True},
             ]), \
             patch.object(self.dialog, '_sync') as sync:
            self.dialog.send.click()
            self.assertIs(self.dialog.session, send_session)
            self.dialog.resume.click()

        self.assertEqual(start.call_args_list, [call('send'), call('receipt')])
        sync.assert_called_once()
        self.assertTrue(sync.call_args.kwargs['all_companies'])
