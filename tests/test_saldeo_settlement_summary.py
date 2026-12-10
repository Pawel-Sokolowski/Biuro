from datetime import date
from unittest import TestCase
from unittest.mock import Mock

from playwright.sync_api import TimeoutError

from app.integrations.saldeo_web.settlement_summary import (
    PERIOD, PREVIOUS_PERIOD, RANGE, ROWS, SUMMARY_PATH, TABLE_REFRESHED, _range_parts, read_summary, summarize,
)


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
        self.rows.return_value = [{'id': '1', 'accounting': True, 'payroll': False, 'documents': True}]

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
