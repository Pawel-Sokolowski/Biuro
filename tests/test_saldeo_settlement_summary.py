from unittest import TestCase

from app.integrations.saldeo_web.settlement_summary import _range_parts, summarize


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
