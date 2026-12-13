from datetime import date
from unittest import TestCase
from unittest.mock import Mock, patch

from playwright.sync_api import TimeoutError

from app.integrations.saldeo_web.settlement_summary import (
    PERIOD, PREVIOUS_PERIOD, RANGE, ROWS, SUMMARY_PATH, TABLE_REFRESHED, _range_parts, read_summary, summarize,
)
from app.integrations.saldeo_web.settlement_results import apply_summary
from app.db.dao_monthly import get_month_status
from app.db.dao_conn import get_conn
from tests.base import DbTestCase


class SettlementSummaryTests(TestCase):
    def test_reports_distinct_statuses_for_the_selected_period(self):
        rows = [
            {'id': '1', 'accounting': True, 'payroll': False, 'documents': True},
            {'id': '2', 'accounting': True, 'payroll': True, 'documents': False},
        ]
        result = summarize('Listopad 2026', _range_parts('1–2 z 2'), rows)
        self.assertEqual(result, {'state': 'ok', 'period': '2026-11', 'companies': 2,
                                  'accounting': 2, 'payroll': 1, 'documents': 1})

    def test_partial_or_ambiguous_evidence_is_never_counted_as_complete(self):
        row = {'id': '1', 'accounting': True, 'payroll': False, 'documents': True}
        self.assertEqual(summarize('Listopad 2026', (1, 1, 2), [row])['state'], 'partial')
        self.assertEqual(summarize('Listopad 2026', (1, 2, 2), [row, row])['state'], 'unverified')
        self.assertEqual(summarize('Listopad 2026', (1, 1, 1), [{**row, 'payroll': None}])['state'], 'unverified')
        self.assertEqual(summarize('Nieznany okres', (1, 1, 1), [row])['state'], 'unverified')


class SettlementSummaryPeriodTests(TestCase):
    def setUp(self):
        self.config = {'login_url': 'https://saldeo.test'}
        self.page = Mock(url=self.config['login_url'] + SUMMARY_PATH)
        self.locators = {}
        self.page.locator.side_effect = lambda selector: self.locators.setdefault(selector, Mock())
        self.period = self.page.locator(PERIOD)
        self.previous = self.page.locator(PREVIOUS_PERIOD)
        self.expected = self.period.filter.return_value
        self.page.locator(RANGE).inner_text.return_value = '1–1 z 1'
        self.rows = self.page.locator(ROWS).evaluate_all
        self.rows.return_value = [
            {'id': '1', 'company_name': 'Firma w Saldeo (DEMO.)',
             'accounting': True, 'payroll': False, 'documents': True}
        ]

    def test_selects_previous_month_across_year_boundary(self):
        self.period.inner_text.side_effect = ['Styczeń 2027', 'Grudzień 2026']

        result = read_summary(self.page, self.config, today=date(2027, 1, 2))

        self.previous.click.assert_called_once()
        self.expected.wait_for.assert_called_once_with(state='visible')
        snapshot = self.page.evaluate_handle.return_value
        self.page.wait_for_function.assert_any_call(
            TABLE_REFRESHED, arg={'selector': ROWS, 'before': snapshot}, timeout=15000,
        )
        snapshot.dispose.assert_called_once()
        self.assertEqual((result['state'], result['period']), ('ok', '2026-12'))

    def test_reads_an_already_selected_previous_month_without_clicking(self):
        self.period.inner_text.return_value = 'Listopad 2026'

        result = read_summary(self.page, self.config, today=date(2026, 12, 10))

        self.previous.click.assert_not_called()
        self.assertEqual((result['state'], result['period']), ('ok', '2026-11'))
        self.assertEqual(result['rows'], self.rows.return_value)
        self.assertEqual(result['detected_on'], '2026-12-10')

    def test_does_not_read_current_month_if_change_cannot_be_confirmed(self):
        self.period.inner_text.return_value = 'Grudzień 2026'
        self.expected.wait_for.side_effect = TimeoutError('period did not change')

        result = read_summary(self.page, self.config, today=date(2026, 12, 10))

        self.assertEqual(result, {'state': 'period_unverified'})
        self.rows.assert_not_called()

    def test_does_not_count_stale_rows_after_the_month_label_changes(self):
        self.period.inner_text.side_effect = ['Grudzień 2026', 'Listopad 2026']
        self.page.wait_for_function.side_effect = TimeoutError('table did not refresh')

        result = read_summary(self.page, self.config, today=date(2026, 12, 10))

        self.assertEqual(result, {'state': 'period_unverified'})
        self.rows.assert_not_called()

    def test_keeps_the_page_size_when_all_companies_fit_on_one_page(self):
        self.period.inner_text.return_value = 'Listopad 2026'
        self.page.locator(RANGE).inner_text.return_value = '1–120 z 120'
        self.rows.return_value = [
            {'id': str(number), 'accounting': True, 'payroll': False, 'documents': True}
            for number in range(1, 121)
        ]

        result = read_summary(self.page, self.config, today=date(2026, 12, 10))

        self.assertEqual((result['state'], result['companies']), ('ok', 120))
        self.page.get_by_role.assert_not_called()

    def test_rejects_an_unexpected_month_without_clicking(self):
        self.period.inner_text.return_value = 'Październik 2026'

        result = read_summary(self.page, self.config, today=date(2026, 12, 10))

        self.assertEqual(result, {'state': 'period_unverified'})
        self.previous.click.assert_not_called()
        self.rows.assert_not_called()


class SettlementResultTests(DbTestCase):
    month = '2026-11'

    def stage_requests(self):
        with get_conn() as conn:
            return {row['company_id']: row['revision'] for row in conn.execute(
                'SELECT company_id, revision FROM enova_stage_requests WHERE period = %s', (self.month,),
            )}

    def test_saves_separate_stages_and_first_detection_days_and_queues_enova(self):
        company = self.make_company('Nazwa w Biuro', nazwa_saldeo_firmy='DEMO.', nip='1234567890')
        row = {'company_name': 'Inna nazwa (DEMO.)', 'accounting': False, 'payroll': True}
        snapshot = {'state': 'ok', 'period': self.month, 'detected_on': '2026-12-10', 'rows': [row]}

        result = apply_summary(snapshot)
        self.assertEqual((result['new_accounting'], result['new_payroll']), (0, 1))
        self.assertNotIn('rows', result)
        status = get_month_status(company, self.month)
        self.assertEqual((status['etap'], status['etap_kadry']), ('Brak', 'Wysłane wyniki'))
        self.assertEqual(status['saldeo_kadry_wykryto'], date(2026, 12, 10))
        self.assertIsNone(status['saldeo_ksiegowosc_wykryto'])
        first_request = self.stage_requests()[company]

        row['accounting'] = True
        snapshot['detected_on'] = '2026-12-11'
        result = apply_summary(snapshot)
        status = get_month_status(company, self.month)
        self.assertEqual((result['new_accounting'], result['new_payroll']), (1, 0))
        self.assertEqual((status['etap'], status['etap_kadry']), ('Wysłane wyniki', 'Wysłane wyniki'))
        self.assertEqual(status['saldeo_ksiegowosc_wykryto'], date(2026, 12, 11))
        self.assertEqual(status['saldeo_kadry_wykryto'], date(2026, 12, 10))
        requests = self.stage_requests()
        self.assertNotEqual(requests[company], first_request)

        result = apply_summary({**snapshot, 'detected_on': '2026-12-12'})
        self.assertEqual((result['new_accounting'], result['new_payroll']), (0, 0))
        self.assertEqual(get_month_status(company, self.month), status)
        self.assertEqual(self.stage_requests(), requests)

        from app.services.enova_stage import run
        config = {'enabled': True, 'monthly_counts_from': self.month,
                  'sources': [{'database': 'Demo', 'nip': '1234567890', 'accounting_type': 'KH'}]}
        with patch('app.integrations.enova.connection_settings.load_connection', return_value=config), \
                patch('app.integrations.enova.document_counts.fetch_counts', return_value=[
                    {'nip': '1234567890', 'miesiac': self.month, 'dokumenty': 42, 'pozycje_bankowe': 0},
                ]) as fetch:
            self.assertEqual(run()['mode'], 'applied')
        fetch.assert_called_once()
        self.assertEqual(get_month_status(company, self.month)['ilosc_dok'], 42)

        from PyQt6.QtCore import Qt
        from app.monthly_view.monthly_view_logic import MonthlyViewLogic
        from app.monthly_view.monthly_view_model import MonthlyViewModel

        row = next(row for row in MonthlyViewLogic(1).get_monthly_rows(self.month, 0, 'Wszystkie')
                   if row['id'] == company)
        for mode, expected in (('ksiegowosc', '11.12.2026'), ('kadry', '10.12.2026')):
            model = MonthlyViewModel([row], mode)
            stage = model.index(0, model.COL_ETAP)
            self.assertEqual(model.data(stage), 'Wysłane wyniki')
            self.assertEqual(model.data(stage, Qt.ItemDataRole.ToolTipRole), f'Wykryto w Saldeo {expected}')

    def test_partial_summary_and_unmatched_or_duplicate_codes_do_not_change_stages(self):
        company = self.make_company('Znana firma', nazwa_saldeo_firmy='DEMO.')
        row = {'company_name': 'Firma w Saldeo (DEMO.)', 'accounting': True, 'payroll': False}
        snapshot = {'state': 'partial', 'period': self.month, 'detected_on': '2026-12-10', 'rows': [row]}
        apply_summary(snapshot)
        self.assertIsNone(get_month_status(company, self.month))
        result = apply_summary({
            **snapshot, 'state': 'ok',
            'rows': [row, {**row, 'company_name': 'Druga firma (DEMO.)', 'accounting': False},
                     {**row, 'company_name': 'Firma bez kropki (DEMO)'}],
        })
        self.assertEqual((result['unknown_company'], result['ambiguous_company']), (1, 1))
        self.assertIsNone(get_month_status(company, self.month))
        self.assertEqual(self.stage_requests(), {})

    def test_verified_document_receipt_excludes_company_from_document_reminders(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        from app.services.email_reminders import _candidates

        company = self.make_company('Dokumenty z Saldeo', nazwa_saldeo_firmy='DEMO.',
                                    adres_email='demo@example.test', ksiegowa_id=1)
        observation = {'state': 'ok', 'period': self.month, 'detected_on': '2026-12-10', 'rows': [
            {'company_name': 'Firma w Saldeo (DEMO.)', 'accounting': False, 'payroll': False, 'documents': True},
        ]}
        result = apply_summary(observation)
        status = get_month_status(company, self.month)
        self.assertEqual((result['new_documents'], status['dokumenty_dostarczone']), (1, 1))
        self.assertEqual((status['data_dostarczenia'], status['etap']), ('2026-12-10', 'Brak'))
        self.assertEqual(apply_summary({**observation, 'detected_on': '2026-12-11'})['new_documents'], 0)
        with get_conn() as conn:
            now = datetime(2026, 12, 12, tzinfo=ZoneInfo('Europe/Warsaw'))
            self.assertEqual(list(_candidates(conn, 'documents', now, company)), [])

    def test_payroll_save_preserves_the_accounting_status_detected_by_saldeo(self):
        from app.db.dao_monthly import save_month_status
        from app.monthly_view.monthly_view_logic import MonthlyViewLogic

        company = self.make_company('Równoległy zapis', nazwa_saldeo_firmy='DEMO.')
        save_month_status(company, self.month, {'etap': 'Zaksięgowane', 'sekundy_ksiegowosc': 480})
        snapshot = {'state': 'ok', 'period': self.month, 'detected_on': '2026-12-10', 'rows': [
            {'company_name': 'Firma w Saldeo (DEMO.)', 'accounting': True, 'payroll': False, 'documents': True},
        ]}

        def persist_after_saldeo(*args):
            apply_summary(snapshot)
            save_month_status(*args)

        logic = MonthlyViewLogic(1)
        logic.aktualny_miesiac = self.month
        with patch('app.monthly_view.monthly_view_logic.save_month_status', side_effect=persist_after_saldeo):
            logic.save_status_for_company(company, etap_kadry='Zatwierdzone')
        status = get_month_status(company, self.month)
        self.assertEqual((status['etap'], status['etap_kadry']), ('Wysłane wyniki', 'Zatwierdzone'))
        self.assertEqual((status['dokumenty_dostarczone'], status['sekundy_ksiegowosc']), (1, 480))
        self.assertIn(company, self.stage_requests())
