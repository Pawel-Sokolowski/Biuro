from datetime import date
import json
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from PyQt6.QtWidgets import QApplication
from app.integrations.enova.document_counts import sql_connection_string
from app.integrations.enova.checking import (history_months, validate_declarations,
    validate_payroll, run_checking_import)
from app.integrations.enova.accounting import list_accounting
from app.db.checking_storage import save_snapshot, save_snapshots
from app.db.dao_conn import get_conn
from tests.base import DbTestCase

NIP = '1234567890'
SOURCE = {'nip': NIP, 'database': 'EnovaA'}


class CheckingRulesTests(TestCase):
    def test_certificate_trust_is_explicit_and_preserves_encryption(self):
        for trust, expected in ((False, 'no'), (True, 'yes')):
            connection = sql_connection_string({'server': 'sql', 'trust_server_certificate': trust}, 'A', 'user', 'pass')
            self.assertIn('Encrypt={yes}', connection)
            self.assertIn('TrustServerCertificate={' + expected + '}', connection)
        with self.assertRaises(ValueError):
            sql_connection_string({'server': 'sql', 'trust_server_certificate': 'false'}, 'A', 'user', 'pass')

    def test_rolling_history_crosses_year_boundary_and_excludes_current_month(self):
        months = history_months('2026-01')
        self.assertEqual(months[0], '2025-01')
        self.assertEqual(months[-1], '2025-12')
        self.assertEqual(len(months), 12)

    def test_upo_acceptance_and_dates_are_not_inferred_from_import_time(self):
        row = {'nip': NIP, 'miesiac': '2026-11', 'department': 'accounting', 'form': 'CIT-8',
               'status': 'accepted', 'sent_at': '2026-11-02T10:00:00', 'upo': 'REF', 'upo_at': '2026-11-03T12:00:00'}
        value = validate_declarations([row], SOURCE, ['2026-11'])['2026-11'][0]
        self.assertNotEqual(value['sent_at'], value['upo_at'])
        for changed in ({'upo': ''}, {'department': 'invalid'}, {'sent_at': 'bad'}, {'nip': '9999999999'}):
            with self.assertRaises(ValueError):
                validate_declarations([{**row, **changed}], SOURCE, ['2026-11'])
        with self.assertRaises(ValueError):
            validate_declarations([row, row], SOURCE, ['2026-11'])
        self.assertEqual(validate_declarations([], SOURCE, ['2026-11']), {'2026-11': []})

    def test_annual_pit_11_rows_can_be_distinguished_by_enova_document_id(self):
        annual = {'nip': NIP, 'miesiac': '2024-12', 'department': 'payroll', 'form': 'PIT-11',
                  'status': 'accepted', 'upo': 'REF', 'sent_at': None, 'upo_at': None}
        rows = [{**annual, 'source_id': '41', 'document_number': 'PIT11/2024/12/01'},
                {**annual, 'source_id': '42'}]
        entries = validate_declarations(rows, SOURCE, ['2024-12'])['2024-12']
        self.assertEqual([entry['source_id'] for entry in entries], ['41', '42'])
        self.assertEqual(entries[0]['document_number'], 'PIT11/2024/12/01')
        with self.assertRaises(ValueError):
            validate_declarations([rows[0], rows[0]], SOURCE, ['2024-12'])
        with self.assertRaises(ValueError):
            validate_declarations([{**annual, 'employee_name': 'Anna Kowalska'}], SOURCE, ['2024-12'])

    def test_unknown_tax_status_preserves_raw_code_without_inventing_dates_or_acceptance(self):
        row = {'nip': NIP, 'miesiac': '2026-11', 'department': 'accounting', 'form': 'VAT-UE',
               'status': 'unknown', 'raw_status': 'Enova=17; MF=200',
               'sent_at': None, 'upo': '', 'upo_at': None}
        value = validate_declarations([row], SOURCE, ['2026-11'])['2026-11'][0]
        self.assertEqual(value['raw_status'], 'Enova=17; MF=200')
        self.assertEqual(value['status'], 'unknown')
        self.assertIsNone(value['sent_at'])
        self.assertIsNone(value['upo_at'])
        with self.assertRaises(ValueError):
            validate_declarations([{**row, 'status': 'accepted'}], SOURCE, ['2026-11'])
        from app.integrations.enova.jpk import validate_jpk
        jpk = validate_jpk([row], SOURCE, ['2026-11'])['2026-11']
        self.assertEqual(jpk['raw_status'], row['raw_status'])
        self.assertEqual(jpk['status'], 'unknown')

    def test_source_processing_error_and_cancellation_are_distinct_from_mf_rejection(self):
        from app.accounting.insights import declaration_issue
        row = {'nip': NIP, 'miesiac': '2026-11', 'department': 'accounting', 'form': 'VAT-UE',
               'sent_at': None, 'upo': '', 'upo_at': None}
        for status, message in (('failed', 'Błąd przetwarzania'), ('cancelled', 'Anulowana'), ('rejected', 'Odrzucona')):
            value = validate_declarations([{**row, 'status': status}], SOURCE, ['2026-11'])['2026-11'][0]
            self.assertEqual(declaration_issue(value), message)

    def test_payroll_requires_explicit_empty_month_and_rejects_duplicate_types(self):
        row = {'nip': NIP, 'miesiac': '2026-11', 'rodzaj': 'Lista płac', 'liczba': 2}
        self.assertEqual(validate_payroll([row], SOURCE, ['2026-11'])['2026-11'], {'Lista płac': 2})
        with self.assertRaises(ValueError):
            validate_payroll([], SOURCE, ['2026-11'])
        with self.assertRaises(ValueError):
            validate_payroll([row, row], SOURCE, ['2026-11'])
        self.assertEqual(validate_payroll([{**row, 'rodzaj': None, 'liczba': 0}], SOURCE, ['2026-11']), {'2026-11': {}})

    def test_old_tab_permission_is_preserved(self):
        from app.security.authorization import parse_tabs
        self.assertIn('Sprawdzanie', parse_tabs('Pulpit|Księgowość'))
        self.assertNotIn('Sprawdzanie', parse_tabs('Pulpit'))


class CheckingIntegrationTests(DbTestCase):
    def setUp(self):
        super().setUp()
        with get_conn() as conn:
            self.admin = conn.execute('SELECT id FROM pracownicy WHERE is_admin=1').fetchone()[0]
        self.company = self.make_company(nip=NIP, forma_opodatkowania='Ryczałt')

    def test_independent_backfill_does_not_touch_manual_count_or_stage(self):
        with get_conn() as conn:
            conn.execute("INSERT INTO statusy_miesieczne(firma_id,miesiac,ilosc_dok,etap) VALUES (%s,'2026-11',77,'Brak')", (self.company,))
        config = {'enabled': True, 'months_back': 1, 'sources': [SOURCE]}
        def fetch(config, source, months, *, result_kind):
            return [{'nip': NIP, 'miesiac': month, 'dokumenty': 1 if month == '2025-11' else 0,
                     'pozycje_bankowe': 0, 'rodzaje': {'AMO': 1} if month == '2025-11' else {}} for month in months]
        with patch('app.integrations.enova.checking.fetch_counts', side_effect=fetch) as remote, \
             patch('app.integrations.enova.checking.save_snapshots', wraps=save_snapshots) as batches:
            first = run_checking_import(config, apply=True, today=date(2026, 11, 12))
            second = run_checking_import(config, apply=True, today=date(2026, 11, 12))
            self.assertTrue(first[0]['ok'], first)
            self.assertEqual(second[0]['mode'], 'skipped')
            remote.assert_called_once()
            batches.assert_called_once()
            _, source, snapshots = batches.call_args.args
            self.assertEqual(source, 'enova_checking')
            self.assertEqual([(company_id, month) for company_id, month, _ in snapshots],
                             [(self.company, month) for month in history_months('2026-11') + ['2026-11']])
        with get_conn() as conn:
            self.assertEqual(tuple(conn.execute('SELECT ilosc_dok,etap FROM statusy_miesieczne WHERE firma_id=%s', (self.company,)).fetchone()), (77, 'Brak'))
        from app.integrations.enova.accounting import active_types
        row = next(row for row in list_accounting(self.admin, '2026-11') if row['id'] == self.company)
        self.assertEqual(active_types(row, 'accounting'), {'AMO'})

    def test_failed_hr_read_can_be_retried_on_the_same_day(self):
        config = {'enabled': True, 'months_back': 1, 'sources': [{**SOURCE, 'hr_events_query': 'hr.sql'}]}
        day = date(2026, 11, 29)
        counts = [{'nip': NIP, 'miesiac': '2026-11', 'dokumenty': 0, 'pozycje_bankowe': 0, 'rodzaje': {}}]
        with patch('app.integrations.enova.checking.fetch_counts', return_value=counts), \
             patch('app.integrations.enova.hr_events.fetch_events', side_effect=[RuntimeError('temporary'), []]) as fetch:
            first, = run_checking_import(config, apply=True, today=day, months=['2026-11'])
            second, = run_checking_import(config, apply=True, today=day, months=['2026-11'])
        self.assertTrue(first['hr_failed'])
        self.assertFalse(second['hr_failed'])
        self.assertEqual(fetch.call_count, 2)

    def test_history_is_bounded_and_isolated_between_company_ids(self):
        # IDs such as 1 and 11 must never overlap through SQL LIKE wildcards.
        another = self.make_company('Other history')
        with get_conn() as conn:
            conn.execute('UPDATE firmy SET id=%s WHERE id=%s', (int(f'{self.company}1'), another))
            for company_id, month, kind in ((self.company, '2025-10', 'TOO_OLD'), (self.company, '2026-10', 'AMO'),
                                            (int(f'{self.company}1'), '2026-10', 'WRONG_COMPANY')):
                save_snapshot(conn, 'enova_checking', company_id, month,
                              {'documents': {'accounting': {kind: 1}, 'payroll': None}, 'accounting_details': {'private': True}})
        row = next(row for row in list_accounting(self.admin, '2026-11') if row['id'] == self.company)
        from app.integrations.enova.accounting import active_types
        self.assertEqual(active_types(row, 'accounting'), {'AMO'})
        self.assertEqual([report['month'] for report in row['history']], ['2026-10'])
        self.assertNotIn('accounting_details', row['history'][0])

    def test_view_uses_per_company_history_for_red_zero_and_filters_tax(self):
        from app.accounting.accounting_ui import AccountingPage
        app = QApplication.instance()
        self.assertIsNotNone(app)
        common = {'checking': {'documents': {'accounting': {}, 'payroll': None}, 'declarations': None},
                  'snapshot': None, 'jpk': None, 'ilosc_dok': 77}
        rows = [{**common, 'id': self.company, 'nazwa': 'A', 'nip': NIP, 'forma_opodatkowania': 'Ryczałt',
                 'history': [{'month': '2026-10', 'documents': {'accounting': {'AMO': 2}}}]},
                {**common, 'id': 999, 'nazwa': 'B', 'nip': '9999999999', 'forma_opodatkowania': 'KPiR', 'history': []}]
        page = AccountingPage(self.admin)
        page.render(rows, '2026-11')
        headers = [page.table.horizontalHeaderItem(i).text() for i in range(page.table.columnCount())]
        self.assertEqual(headers[4:8], ['Sprzedaż', 'Zakup', 'DW', 'Razem'])
        self.assertNotIn('AMO', headers)
        column = headers.index('DW')
        self.assertEqual(page.table.item(0, column).text(), '0')
        self.assertEqual(page.table.item(0, column).background().color().name(), '#fee2e2')
        self.assertNotEqual(page.table.item(1, column).background().color().name(), '#fee2e2')
        self.assertEqual(page.tabs.tabText(0), 'Księgowość')
        self.assertEqual(page.tabs.tabText(1), 'Kadry')
        self.assertNotIn('payroll', page.comparison_tables)
        selector = page.report_selectors['accounting']
        self.assertEqual(page.comparison_tables['accounting'].rowCount(), 0)
        selector.setCurrentIndex(selector.findData('comparison'))
        self.assertGreater(page.comparison_tables['accounting'].rowCount(), 0)
        self.assertNotIn('Rok temu', [page.comparison_tables['accounting'].horizontalHeaderItem(i).text()
                                     for i in range(page.comparison_tables['accounting'].columnCount())])
        selector.setCurrentIndex(selector.findData('documents'))
        page.tax_filter.setCurrentIndex(page.tax_filter.findData('KPIR'))
        self.assertEqual(page.table.rowCount(), 1)
        self.assertEqual(page.table.item(0, 0).text(), 'B')
        page.close()

    def test_documents_show_sales_totals_alongside_symbols_without_declaration_columns(self):
        from app.accounting.accounting_ui import AccountingPage

        with get_conn() as conn:
            conn.execute("UPDATE firmy SET forma_opodatkowania='Księgi rachunkowe' WHERE id=%s", (self.company,))
        config = {'enabled': True, 'months_back': 1, 'sources': [SOURCE]}
        data = {'nip': NIP, 'miesiac': '2026-11', 'dokumenty': 10, 'pozycje_bankowe': 0,
                'rodzaje': {'SPT': 3, 'SPUUE': 4, 'Własna definicja': 2, 'ZP': 1},
                'sprzedaz': 9, 'zakup': 1}
        with patch('app.integrations.enova.checking.fetch_counts', return_value=[data]):
            result, = run_checking_import(config, apply=True, today=date(2026, 11, 12), months=['2026-11'])
        self.assertTrue(result['ok'], result)
        company = next(row for row in list_accounting(self.admin, '2026-11') if row['id'] == self.company)
        legacy = {'id': 999, 'nazwa': 'Starsze dane KH', 'forma_opodatkowania': 'KH',
                  'snapshot': {'by_type': {'SPU': 1, 'SPT': 2, 'SPUUE': 4}}, 'ilosc_dok': 7}
        unknown = {'id': 1000, 'nazwa': 'Brak danych', 'forma_opodatkowania': 'KH'}
        simple = {'id': 1001, 'nazwa': 'KPiR', 'forma_opodatkowania': 'KPiR',
                  'checking': {'documents': {'accounting': {'SPU': 2, 'ZR': 1, 'DW': 0}}}}
        page = AccountingPage(self.admin, department='accounting')
        self.addCleanup(page.close)
        page.render([company, legacy, unknown, simple], '2026-11')
        table = page.table
        headers = [table.horizontalHeaderItem(i).text() for i in range(table.columnCount())]
        self.assertEqual(headers[-1], 'Ilość dokumentów\nWidok miesięczny')
        self.assertFalse(any('JPK' in header or 'UPO' in header for header in headers))
        self.assertNotIn('Ostatni odczyt', headers)

        def shown(row, header):
            return table.item(row, headers.index(header)).text()

        self.assertEqual([shown(i, 'Sprzedaż') for i in range(4)], ['9', '7', '—', '2'])
        self.assertEqual(shown(0, 'Zakup'), '1')
        self.assertEqual(shown(0, 'SPT'), '3')
        self.assertEqual(shown(0, 'SPUUE'), '4')
        self.assertEqual(shown(1, 'SPU'), '1')
        self.assertEqual(shown(3, 'SPU'), '—')
        self.assertEqual(shown(0, 'Dokumenty razem'), '10')
        selector = page.report_selectors['accounting']
        self.assertGreaterEqual(selector.findData('form:JPKVAT'), 0)

    def test_declaration_reports_show_jpk_vat_without_obsolete_vat_7_entries(self):
        from app.accounting.accounting_ui import AccountingPage
        from app.integrations.enova.accounting import declaration_entries

        company = {'id': self.company, 'nazwa': 'Klient', 'status_vat': 'Czynny',
                   'checking': {'declarations': [
                       {'department': 'accounting', 'form': form, 'status': 'prepared', 'upo': ''}
                       for form in ('VAT', 'VAT-7', 'VAT-7K', 'VAT-7D', 'VAT-UE')
                   ]},
                   'jpk': {'status': 'accepted', 'upo': 'REF', 'form_variant': 'JPK_V7M'}}
        self.assertEqual({entry['form'] for entry in declaration_entries(company, 'accounting')},
                         {'JPK_VAT', 'VAT-UE'})
        page = AccountingPage(self.admin, department='accounting')
        self.addCleanup(page.close)
        page.render([company], '2026-11')
        selector = page.report_selectors['accounting']
        for key in ('VAT', 'VAT7', 'VAT7K', 'VAT7D'):
            self.assertEqual(selector.findData('form:' + key), -1)
        selector.setCurrentIndex(selector.findData('declarations'))
        table = page.declaration_tables['accounting']
        self.assertEqual({table.item(i, 3).text() for i in range(table.rowCount())}, {'JPK_VAT', 'VAT-UE'})

    def test_annual_tax_report_uses_year_and_keeps_predictions_separate_from_filings(self):
        from app.accounting.accounting_ui import AccountingPage
        from app.accounting.annual_tax import read_year
        from app.services.declaration_year import read_enova

        other = self.make_company('Spółka roczna', forma_opodatkowania='CIT 9%')
        form = {'department': 'payroll', 'form': 'PIT-11', 'status': 'accepted', 'upo': 'REF'}
        with get_conn() as conn:
            save_snapshot(conn, 'enova_checking', self.company, '2023-12', {'declarations': [form]})
        declaration = {**form, 'nip': NIP, 'miesiac': '2024-12'}
        rows = [
            {**declaration, 'source_id': '1', 'employee_id': '41', 'employee_name': 'Anna Kowalska'},
            {**declaration, 'source_id': '2', 'employee_name': 'Jan Nowak', 'status': 'not_sent', 'upo': ''},
            {**declaration, 'source_id': '3'},
        ]
        with patch('app.services.declaration_year.fetch_counts', return_value=rows):
            result = read_enova({}, {**SOURCE, 'declarations_query': 'declarations.sql'}, self.company, ['2024-12'])
        self.assertEqual(result['documents'], 3)
        payload = read_year(self.admin, 2024, 'payroll')
        company = next(row for row in payload['companies'] if row['id'] == self.company)
        self.assertEqual([entry['source_id'] for entry in company['declarations']], ['1', '2', '3'])
        self.assertEqual([entry['employee_id'] for entry in company['declarations']], ['41', '', ''])
        self.assertIn('PIT-11', company['expected'])
        following = read_year(self.admin, 2025, 'payroll')
        company = next(row for row in following['companies'] if row['id'] == self.company)
        self.assertEqual(company['declarations'], [])
        self.assertFalse(company['checked'])
        self.assertIn('poprzednim roku', company['expected']['PIT-11'])
        accounting = read_year(self.admin, 2024, 'accounting')
        company = next(row for row in accounting['companies'] if row['id'] == other)
        self.assertEqual(company['expected'], {'CIT-8': 'Zakres rozliczenia rocznego'})

        page = AccountingPage(self.admin, department='payroll')
        self.addCleanup(page.close)
        month_before = page.month.currentText()
        page.month._view_year = 2024
        page.month._choose_year()
        selector = page.report_selectors['payroll']
        self.assertEqual(selector.currentData(), 'annual_tax')
        self.assertEqual(selector.findData('form:PIT11'), -1)
        panel = page.annual_tax_panels['payroll']
        self.assertEqual(panel.year.value(), 2024)
        panel.rows = payload['companies']
        panel.render()
        self.assertEqual(panel.table.rowCount(), 3)
        self.assertEqual({panel.table.item(row, 5).text(): panel.table.item(row, 6).text() for row in range(3)},
                         {'Anna Kowalska': 'Przyjęty (UPO)', 'Jan Nowak': 'Niewysłany',
                          'Nie ustalono pracownika': 'Przyjęty (UPO)'})
        panel.set_search('Nowak')
        self.assertEqual(panel.table.rowCount(), 1)
        self.assertEqual(panel.table.item(0, 5).text(), 'Jan Nowak')
        panel.table.selectRow(0)
        self.assertEqual(page.selected_company_ids(), [self.company])
        selector.setCurrentIndex(selector.findData('documents'))
        self.assertEqual(page.month.currentText(), month_before)

    def test_platnik_actions_are_available_from_the_default_payroll_report(self):
        from app.accounting.accounting_ui import AccountingPage

        older_server = SimpleNamespace(server_features=())
        with patch('app.accounting.accounting_ui.sys', SimpleNamespace(platform='win32')), \
             patch('app.remote.state.client', return_value=older_server), \
             patch('app.accounting.platnik_filing_ui.PlatnikFilingDialog') as dialog:
            page = AccountingPage(self.admin, department='payroll')
            self.addCleanup(page.close)
            self.assertEqual(page.report_selectors['payroll'].currentData(), 'documents')
            self.assertTrue(page.platnik_gui_button.isVisibleTo(page))
            self.assertTrue(page.platnik_filing_button.isVisibleTo(page))
            self.assertEqual(page.rows, [])
            page.platnik_gui_button.click()
            self.assertIn('aktualizacji usługi Biuro', page.platnik_gui_note.text())
            page.platnik_filing_button.click()
            dialog.return_value.exec.assert_called_once()
            self.assertIsNone(dialog.call_args.kwargs['information_plan'])
            self.assertEqual(dialog.call_args.kwargs['information_scope'], ())

    def test_checking_excludes_archived_companies_even_with_a_saved_declaration(self):
        from app.db.checking_storage import read_snapshot
        from app.db.dao_companies import archive_company, set_company_status
        from app.utils.crypto import encrypt_password

        month = '2026-11'
        payload = encrypt_password(json.dumps({'imported_at': '2026-12-01', 'declarations': []}))
        with get_conn() as conn:
            save_snapshot(conn, 'platnik_declarations', self.company, month, payload)
        archive_company(self.company)
        suspended = self.make_company('Zawieszony klient')
        set_company_status(suspended, 'Zawieszone')

        ids = {row['id'] for row in list_accounting(self.admin, month)}
        self.assertNotIn(self.company, ids)
        self.assertIn(suspended, ids)
        with get_conn() as conn:
            self.assertEqual(read_snapshot(conn, 'platnik_declarations', self.company, month), payload)

    def test_checking_disambiguates_only_civil_companies_with_duplicate_short_names(self):
        from PyQt6.QtCore import Qt
        from app.accounting.accounting_ui import AccountingPage
        from app.db.dao_companies import get_companies_filtered, save_partner

        other = self.make_company('Druga firma do sprawdzenia', forma_dzialalnosci='Spółka z o.o.')
        unique = self.make_company('Unikalna spółka cywilna', nazwa_skrocona='Unikalna', forma_dzialalnosci='s.c.')
        with get_conn() as conn:
            conn.execute("UPDATE firmy SET nazwa_skrocona='Wspólny skrót' WHERE id = ANY(%s)", ([self.company, other],))
            conn.execute("UPDATE firmy SET forma_dzialalnosci='Spółka cywilna' WHERE id = %s", (self.company,))
        save_partner(self.company, {'imie_pierwsze': 'Jan', 'nazwisko': 'Kowalski'})
        save_partner(self.company, {'imie_pierwsze': 'Anna', 'nazwisko': 'Nowak'})
        save_partner(other, {'imie_pierwsze': 'Tomasz', 'nazwisko': 'Inny'})
        save_partner(unique, {'imie_pierwsze': 'Ewa', 'nazwisko': 'Inna'})

        expected = {
            self.company: 'Wspólny skrót',
            other: 'Wspólny skrót',
            unique: 'Unikalna',
        }

        search = get_companies_filtered('Jan Kowalski', 'Wszystkie', None, self.admin)
        self.assertEqual(len(search), 1)
        self.assertEqual(search[0]['id'], self.company)

        rows = list_accounting(self.admin, '2026-11')
        returned = {row['id']: row for row in rows if row['id'] in expected}
        self.assertEqual({company_id: row['nazwa'] for company_id, row in returned.items()}, expected)
        expected[self.company] = 'Wspólny skrót — Anna Nowak, Jan Kowalski'
        self.assertEqual({company_id: row['nazwa_wyswietlana'] for company_id, row in returned.items()}, expected)

        page = AccountingPage(self.admin)
        self.addCleanup(page.close)
        page.render(rows, '2026-11')
        selector = page.report_selectors['accounting']
        selector.setCurrentIndex(selector.findData('comparison'))
        table = page.comparison_tables['accounting']
        table.frozen_column.horizontalHeader().sectionDoubleClicked.emit(0)
        seen = set()
        for row in range(table.rowCount()):
            item = table.item(row, 0)
            company_id = item.data(Qt.ItemDataRole.UserRole)
            if company_id not in expected:
                continue
            seen.add(company_id)
            self.assertEqual(item.text(), expected[company_id])
            table.selectRow(row)
            self.assertEqual(page.selected_company_ids(), [company_id])
        self.assertEqual(seen, set(expected))

        page.search.setText('Druga firma do sprawdzenia')
        self.assertEqual(table.rowCount(), 1)
        self.assertEqual(table.item(0, 0).data(Qt.ItemDataRole.UserRole), other)
        page.search.setText('Anna Nowak')
        self.assertEqual(table.rowCount(), 1)
        self.assertEqual(table.item(0, 0).data(Qt.ItemDataRole.UserRole), self.company)

    def test_hr_uses_one_company_identity_for_all_civil_partnership_employee_records(self):
        from PyQt6.QtCore import Qt
        from app.accounting.accounting_ui import AccountingPage

        company = {'id': self.company, 'nip': NIP, 'forma_dzialalnosci': 's.c.',
                   'nazwa': 'Spółka — Jan Kowalski, Anna Nowak', 'nazwa_podstawowa': 'Spółka'}
        company['hr'] = {'events': [
            {'event_type': kind, 'event_id': str(index), 'employee_id': '23', 'employee_name': 'Pracownik Testowy',
             'due_date': None, 'status': 'active'}
            for index, kind in enumerate(('contract_end', 'medical_exam', 'ohs_training'), 1)
        ]}
        page = AccountingPage(self.admin, department='payroll')
        self.addCleanup(page.close)
        page.render([company], '2026-11')
        reports = page.report_selectors['payroll']
        reports.setCurrentIndex(reports.findData('hr'))
        page.hr_range.setCurrentIndex(page.hr_range.findData(None))
        self.assertEqual(page.hr_table.rowCount(), 3)
        for row in range(3):
            self.assertEqual(page.hr_table.item(row, 0).text(), 'Spółka')
            self.assertEqual(page.hr_table.item(row, 0).data(Qt.ItemDataRole.UserRole), self.company)
            self.assertEqual(page.hr_table.item(row, 1).text(), NIP)

    def test_payroll_view_shows_employee_declarations_and_hr_without_comparisons(self):
        from app.accounting.accounting_ui import AccountingPage
        entry = {'department': 'payroll', 'form': 'ZUS RCA', 'status': 'not_sent',
                 'employee_id': '23', 'employee_name': 'Anna Test', 'upo': '', 'source_system': 'enova'}
        row = {'id': self.company, 'nazwa': 'Firma Test', 'nip': NIP, 'kadrowa': 'Kadrowa Biura',
               'forma_opodatkowania': 'Ryczałt', 'history': [],
               'checking': {'documents': {'accounting': {}, 'payroll': {'Umowa': 1}}, 'declarations': [entry]},
               'hr': {'events': [{'employee_id': '23', 'employee_name': 'Anna Test', 'event_type': 'contract_end',
                                  'status': 'active', 'due_date': None, 'document_number': 'U/23'}]}}
        with patch('app.preferences.department.default_department', return_value='payroll'):
            page = AccountingPage(self.admin)
            page.render([row], '2026-11')
            self.assertEqual(page.tabs.currentIndex(), 1)
            self.assertNotIn('payroll', page.comparison_tables)
            reports = page.report_selectors['payroll']
            reports.setCurrentIndex(reports.findData('declarations'))
            table = page.declaration_tables['payroll']
            self.assertEqual(table.item(0, 2).text(), 'Anna Test (23)')
            self.assertEqual(table.item(0, 1).text(), 'Kadrowa Biura')
            selector = page.declaration_filters['payroll']
            selector.setCurrentIndex(selector.findData('accepted'))
            self.assertEqual(table.rowCount(), 0)
            selector.setCurrentIndex(selector.findData('to_send'))
            self.assertEqual(table.rowCount(), 1)
            reports.setCurrentIndex(reports.findData('hr'))
            page.hr_range.setCurrentIndex(page.hr_range.findData(None))
            self.assertEqual(page.hr_table.item(0, 3).text(), 'Anna Test (23)')
            self.assertEqual(page.hr_table.item(0, 4).text(), 'U/23')
            reports.setCurrentIndex(reports.findData('ezla'))
            from app.integrations.ezla.report import Report, Certificate
            report = Report(nip=NIP, payer_name='Firma Test', generated_at='2026-11-12', certificates=[
                Certificate('Anna Test', '00000000000', 'PESEL', 'ZZ', '1', 'Anulowane',
                            '2026-11-01', '2026-11-01', '2026-11-10')])
            page.ezla_panel.render({'report': report, 'company': {'id': self.company, 'nazwa': 'Firma Test'}, 'database': 'EnovaTest'})
            self.assertEqual(page.ezla_panel.table.item(0, 2).text(), 'PESEL: *******0000')
            self.assertEqual(page.ezla_panel.table.item(0, 4).text(), 'Anulowane')
            self.assertEqual(page.ezla_panel.table.item(0, 8).text(), 'Brak potwierdzenia')
            self.assertIn('potwierdzenia dodatku enova', page.ezla_panel.summary.text())
            page.ezla_panel.clear()
            self.assertEqual(page.ezla_panel.table.rowCount(), 1)
            self.assertEqual(page.ezla_panel.table.item(0, 4).text(), 'Nie wczytano raportu XML')
            page.tabs.setCurrentIndex(0)
            page.apply_department_default()
            self.assertEqual(page.tabs.currentIndex(), 1)
            page.close()
