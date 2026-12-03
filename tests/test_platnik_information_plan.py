from unittest import TestCase
from unittest.mock import Mock, patch

from app.db.dao_conn import get_conn
from app.integrations.platnik import information_plan as catalogue
from app.services.platnik_gui import information_plan
from tests.base import DbTestCase


class PlatnikInformationPlanTests(TestCase):
    def test_reads_only_requested_payers_and_reports_each_skip_without_returning_unsafe_symbols(self):
        nips = [f'{index:010}' for index in range(1, 7)]
        connection = Mock()
        cursor = connection.cursor.return_value
        cursor.execute.return_value.fetchall.return_value = [
            (nips[0], ' BANK ', 1),
            (nips[1], 'Duplicate A', 1),
            (nips[1], 'Duplicate B', 1),
            (nips[3], '   ', 2),
            (nips[4], 'Duplicate symbol', 2),
            (nips[5], 'duplicate    a', 1),
            ('9999999999', 'Out of scope', 1),
        ]
        with patch.object(catalogue, 'load', return_value={}), \
             patch.object(catalogue, 'connect', return_value=connection):
            payers, skipped = catalogue.read_payer_catalogue(nips)
        self.assertEqual(payers, [{'nip': nips[0], 'symbol': 'BANK'}])
        self.assertEqual(skipped, {
            'missing_payer': 1, 'ambiguous_payer': 1, 'missing_symbol': 1, 'ambiguous_symbol': 2,
        })
        sql, parameter = cursor.execute.call_args.args
        self.assertEqual(sql.count('?'), 1)
        self.assertNotIn(nips[0], sql)
        self.assertEqual(parameter, '<p>' + ''.join(f'<n>{nip}</n>' for nip in nips) + '</p>')
        connection.close.assert_called_once()

    def test_empty_scope_does_not_connect(self):
        with patch.object(catalogue, 'connect') as connect:
            payers, skipped = catalogue.read_payer_catalogue([])
        self.assertEqual(payers, [])
        self.assertFalse(any(skipped.values()))
        connect.assert_not_called()


class PlatnikInformationScopeTests(DbTestCase):
    def test_includes_civil_partners_and_excludes_invalid_and_conflicting_companies(self):
        from app.db.dao_companies import save_partner

        partnership = self.make_company('Civil', nip='1112223344', forma_dzialalnosci='s.c.')
        save_partner(partnership, {'imie_pierwsze': 'Anna', 'nazwisko': 'Testowa', 'nip': '7778889900'})
        invalid = self.make_company('Invalid NIP')
        ambiguous = self.make_company('Ambiguous', nip='3332221144')
        other = self.make_company('Out of scope duplicate', nip='2221114433')
        self.make_company('Out of scope unique', nip='9998887766')
        with get_conn() as conn:
            conn.execute('UPDATE firmy SET nip=%s WHERE id=%s', ('3332221144', other))
        candidates = [{'nip': '1112223344', 'symbol': 'Civil'}, {'nip': '7778889900', 'symbol': 'Partner'}]
        with patch('app.services.platnik_gui.assigned_company_ids', return_value={partnership, invalid, ambiguous}), \
             patch.object(catalogue, 'read_payer_catalogue', return_value=(candidates, {'missing_payer': 0})) as read:
            plan = information_plan(1)
        read.assert_called_once_with({'1112223344', '7778889900'})
        self.assertEqual(plan, {'payers': candidates, 'skipped': {
            'missing_payer': 0, 'invalid_company': 1, 'ambiguous_nip': 1,
        }})

    def test_requires_checking_tab_before_reading_catalogue(self):
        with patch('app.integrations.enova.accounting.allowed_tabs', return_value=[]), \
             patch.object(catalogue, 'read_payer_catalogue') as read:
            with self.assertRaises(PermissionError):
                information_plan(1)
        read.assert_not_called()
