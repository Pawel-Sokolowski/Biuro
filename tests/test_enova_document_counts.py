from copy import deepcopy
from datetime import date
from decimal import Decimal
from unittest import TestCase
from unittest.mock import Mock, patch
from types import SimpleNamespace
import tempfile
from pathlib import Path

from app.integrations.enova.document_counts import (billing_count, calculate_total, requested_months,
    validate_rows, run_import, fetch_counts, normalize_nip, sql_credentials)
from app.db.dao_conn import get_conn
from tests.base import DbTestCase

SOURCE = {'database': 'ClientA', 'nip': '1234567890', 'accounting_type': 'KH'}


def row(month='2026-11', documents=10, bank=5, nip='1234567890'):
    return {'nip': nip, 'miesiac': month, 'dokumenty': documents, 'pozycje_bankowe': bank}


class EnovaRulesTests(TestCase):
    def test_source_definitions_include_custom_names_and_codes_without_names(self):
        from app.integrations.enova.document_counts import _document_type_names

        cursor = Mock()
        cursor.fetchone.return_value = (60,)
        cursor.fetchall.return_value = [('Własny', '  Dokument  specjalny '), ('STP', None), ('AMO', 'AMO')]
        self.assertEqual(_document_type_names(cursor), {'WŁASNY': 'Dokument specjalny', 'STP': '', 'AMO': ''})

    def test_legacy_kh_breakdown_replaces_statement_headers_with_weighted_positions(self):
        payload = {**row(documents=13, bank=15), 'rodzaje': {'SPU': 10, 'WBEW': 3}}
        count, = validate_rows([payload], SOURCE, ['2026-11'])
        self.assertEqual(count.by_type, {'SPU': 10})
        self.assertEqual(count.report_breakdown, {'SPU': 10, 'WBEW': 5})
        self.assertEqual(count.total, 15)

    def test_checking_defaults_to_the_transaction_counting_query(self):
        from app.integrations.enova.checking import checking_source
        from app.integrations.enova.query_defaults import DOCUMENTS_QUERY

        source = checking_source({'database': SOURCE['database'], 'nip': SOURCE['nip']}, {'id': 1})
        self.assertEqual(source['accounting_type'], 'KH')
        self.assertEqual(Path(source['count_query']).name, DOCUMENTS_QUERY)

    def test_individual_types_and_legacy_categories_use_the_same_rounding(self):
        payload = {**row(documents=10, bank=3), 'sprzedaz': 4, 'zakup': 0,
                   'rodzaje': {'SPU': 1, 'SPT': 3, 'AMO': 2, 'SPEC': 4},
                   'pozycje_kasowe': 7, 'pozycje_rkew': 5}
        count, = validate_rows([payload], SOURCE, ['2026-11'])
        self.assertEqual(billing_count(count, 'KH', 3, None, True).total, 13)
        self.assertEqual(billing_count(count, 'KH', 3, ['SPU', 'RKEW', 'WBEW'], True).total, 4)
        self.assertEqual(billing_count(count, 'KH', 3, ['RKVE'], True).total, 1)
        self.assertEqual(billing_count(count, 'KH', 3, ['SPU'], False).total, 4)
        self.assertEqual(billing_count(count, 'KH', 3, [], True).total, 0)
        self.assertEqual(sum(count.report_breakdown.values()), count.total)

    def test_kpir_ryczalt_and_kh_rules(self):
        self.assertEqual(calculate_total('KPIR', 45, 0), 45)
        self.assertEqual(calculate_total('RYCZALT', 27, 0), 27)
        self.assertEqual(calculate_total('KH', 92, 190), 155)
        for bank, expected in [(0, 10), (1, 10), (2, 11), (3, 11), (4, 11), (5, 12), (8, 13)]:
            self.assertEqual(calculate_total('KH', 10, bank), expected)

    def test_year_boundary_and_invalid_window(self):
        self.assertEqual(requested_months(date(2026, 1, 5), 3), ['2025-11', '2025-12', '2026-01'])
        for back in (0, 25, True, '3'):
            with self.assertRaises(ValueError):
                requested_months(date(2026, 1, 5), back)

    def test_missing_duplicate_wrong_month_wrong_company_and_invalid_count_rejected(self):
        cases = [[], [row(), row()], [row(month='2026-10')], [row(nip='9999999999')],
                 [row(documents=None)], [row(bank=-1)], [row(documents=Decimal('1.5'))],
                 [row(documents=True)]]
        for rows in cases:
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                validate_rows(rows, SOURCE, ['2026-11'])
        self.assertEqual(validate_rows([row(documents=0, bank=0)], SOURCE, ['2026-11'])[0].total, 0)
        self.assertEqual(normalize_nip('PL 123-456-78-90'), '1234567890')

    def test_odbc_uses_dates_readonly_tls_and_closes_connection_on_bad_result(self):
        with tempfile.TemporaryDirectory() as directory:
            query = Path(directory) / 'counts.sql'
            query.write_text('SELECT actual_counts WHERE date >= ? AND date < ?')
            source = {**SOURCE, 'count_query': 'counts.sql'}
            connection = Mock()
            cursor = connection.cursor.return_value
            cursor.description = [('nip',), ('miesiac',), ('dokumenty',), ('pozycje_bankowe',)]
            cursor.fetchmany.return_value = [('1234567890', '2026-11', 10, 5)]
            driver = SimpleNamespace(connect=Mock(return_value=connection), drivers=lambda: ['ODBC Driver 18 for SQL Server'])
            with patch.dict('sys.modules', {'pyodbc': driver}), patch.dict('os.environ',
                 {'ENOVA_SQL_USER': 'reader', 'ENOVA_SQL_PASSWORD': 'secret;value}'}):
                rows = fetch_counts({'server': 'sql.example,1433', '_directory': Path(directory)}, source, ['2026-11'])
            self.assertEqual(rows, [row()])
            self.assertEqual(cursor.execute.call_args.args[1:], (date(2026, 11, 1), date(2026, 12, 1)))
            connection.close.assert_called_once()
            self.assertEqual(driver.connect.call_args.kwargs['attrs_before'], {101: 1})
            self.assertIn('Encrypt={yes}', driver.connect.call_args.args[0])
            self.assertIn('TrustServerCertificate={no}', driver.connect.call_args.args[0])
            self.assertIn('PWD={secret;value}}}', driver.connect.call_args.args[0])

    def test_saved_mapping_can_fill_empty_or_pesel_fields_but_never_override_conflicting_nip(self):
        from app.integrations.enova.document_counts import _bind_company_identity
        for identities in ([],[(None,),('',)],[('90010112345',)],[('PL 123-456-78-90',)]):
            with self.subTest(identities=identities):
                cursor = Mock()
                cursor.fetchmany.return_value = identities
                _bind_company_identity(cursor,SOURCE)
                self.assertIn('sp_set_session_context',cursor.execute.call_args.args[0])
                self.assertEqual(cursor.execute.call_args.args[1],'1234567890')
        for identities in ([('1112223344',)],[('1234567890',),('1112223344',)]):
            cursor = Mock()
            cursor.fetchmany.return_value = identities
            with self.assertRaisesRegex(ValueError,'sprzeczny'):
                _bind_company_identity(cursor,SOURCE)
            self.assertEqual(cursor.execute.call_count,1)

    def test_invalid_source_columns_still_close_odbc_connection(self):
        with tempfile.TemporaryDirectory() as directory:
            query = Path(directory) / 'counts.sql'
            query.write_text('SELECT wrong_columns')
            connection = Mock()
            connection.cursor.return_value.description = [('wrong',)]
            driver = SimpleNamespace(connect=Mock(return_value=connection), drivers=lambda: ['ODBC Driver 18 for SQL Server'])
            with patch.dict('sys.modules', {'pyodbc': driver}), patch.dict('os.environ',
                 {'ENOVA_SQL_USER': 'reader', 'ENOVA_SQL_PASSWORD': 'secret'}):
                with self.assertRaises(ValueError):
                    fetch_counts({'server': 'sql', '_directory': Path(directory)},
                                 {**SOURCE, 'count_query': 'counts.sql'}, ['2026-11'])
            connection.close.assert_called_once()


class EnovaImportTests(DbTestCase):
    def setUp(self):
        super().setUp()
        self.company = self.make_company(nip=SOURCE['nip'])
        self.config = {'enabled': True, 'months_back': 1, 'sources': [deepcopy(SOURCE)]}
        with get_conn() as conn:
            conn.execute("INSERT INTO statusy_miesieczne(firma_id,miesiac,ilosc_dok,dokumenty_dostarczone,sekundy_ksiegowosc,etap) "
                         "VALUES (%s,'2026-11',0,1,3600,'Wysłane wyniki')", (self.company,))

    def test_import_uses_saved_company_type_instead_of_legacy_type(self):
        with get_conn() as conn:
            conn.execute("UPDATE firmy SET forma_opodatkowania='KPiR' WHERE id=%s", (self.company,))
        fetched = Mock(return_value=[row(documents=55, bank=0)])
        result = run_import(self.config, apply=True, today=date(2026, 11, 9), fetch=fetched)
        self.assertTrue(result[0]['ok'])
        self.assertEqual(result[0]['counts'], {'2026-11': 55})
        self.assertEqual(fetched.call_args.args[1]['accounting_type'], 'KPIR')
        self.assertTrue(fetched.call_args.args[1]['count_query'].endswith('monthly-documents.sql'))

    def test_individual_types_persist_across_months_and_invalidate_the_daily_count(self):
        from app.companies.checking_obligations import load, save
        from app.db.checking_storage import read_snapshot

        rows = [{**row(documents=5, bank=0), 'rodzaje': {'AMO': 2, 'WŁASNY': 3}}]
        self.assertTrue(self.run_job(rows)[0]['ok'])
        self.assertEqual(self.state()[0], 2)
        self.assertIn('WŁASNY', load(self.company)['_enova_symbols'])

        for chosen, expected in ((['AMO'], 2), (['WŁASNY'], 3), ([], 0), (None, 2)):
            save(self.company, {'2026-10': {'vat_period': 'auto', 'forms': {}, 'document_types': chosen,
                                             'document_types_mode': 'symbols'}}, None)
            result, = self.run_job(rows)
            self.assertTrue(result['ok'], result)
            self.assertEqual(result['counts'], {'2026-11': expected})
            self.assertEqual(self.state()[0], expected)
        with get_conn() as conn:
            snapshot = read_snapshot(conn, 'enova_snapshot', self.company, '2026-11')
        self.assertEqual(snapshot['by_type'], rows[0]['rodzaje'])

    def test_ledger_presets_filter_the_count_and_include_kh_asset_documents(self):
        rows = [{**row(documents=9, bank=0), 'rodzaje': {'SPR': 2, 'CIT-8': 3, 'CIT-8E': 2, 'DWNZC': 2},
                 'rodzaje_rozliczeniowe': {'SPR': 2, 'CIT-8': 3, 'CIT-8E': 2, 'DWNZC': 2, 'OT': 1, 'LT': 1},
                 'pozycje_kasowe': 3}]
        for mode, expected in (('KH', 8), ('KPiR', 5)):
            with self.subTest(mode=mode):
                with get_conn() as conn:
                    conn.execute('UPDATE firmy SET forma_opodatkowania=%s WHERE id=%s', (mode, self.company))
                result, = self.run_job(rows)
                self.assertTrue(result['ok'], result)
                self.assertEqual(result['counts'], {'2026-11': expected})

    def test_company_editor_lists_discovered_and_standard_symbols_for_selection(self):
        from PyQt6.QtCore import QDate
        from app.companies.monthly_setup import MonthlySetup

        page = MonthlySetup(self.company, defer_load=True)
        self.addCleanup(page.close)
        page.saved = {'_enova_symbols': ['WŁASNY'], '_enova_symbol_names': {'WŁASNY': 'Nazwa z bazy firmy'},
                      'periods': {'2026-10': {
            'vat_period': 'auto', 'forms': {}, 'document_types': ['AMO'], 'document_types_mode': 'symbols',
        }}}
        page.month.setDate(QDate(2026, 11, 1))
        page.show_month()
        self.assertTrue({'AMO', 'PKE', 'RKEW', 'WBEW', 'WŁASNY'} <= page.type_checks.keys())
        self.assertTrue(page.type_checks['AMO'].isChecked())
        self.assertFalse(page.type_checks['WŁASNY'].isChecked())
        self.assertEqual(page.type_checks['WŁASNY'].text(), 'WŁASNY — Nazwa z bazy firmy')
        self.assertIn('Amortyzacja', page.type_checks['AMO'].text())
        page.type_checks['WŁASNY'].setChecked(True)
        self.assertEqual(page.edits['2026-11']['document_types'], ['AMO', 'WŁASNY'])

    def test_ryczalt_import_updates_the_same_month_when_the_vat_status_changes(self):
        def read(_config, source, months):
            purchases = 2 if source['vat_czynny'] else 0
            return [{**row(documents=3 + purchases, bank=0), 'sprzedaz': 3, 'zakup': purchases,
                     'rodzaje': {'SPR': 3, **({'ZP': 2} if purchases else {})}}]

        for status, expected in (('Zwolniony', 3), ('Czynny', 5)):
            with self.subTest(status=status):
                with get_conn() as conn:
                    conn.execute("UPDATE firmy SET forma_opodatkowania='Ryczałt',status_vat=%s WHERE id=%s", (status, self.company))
                result, = run_import(self.config, apply=True, today=date(2026, 11, 9), fetch=read)
                self.assertTrue(result['ok'], result)
                self.assertEqual(self.state()[0], expected)

    def run_job(self, rows=None, apply=True):
        return run_import(self.config, apply=apply, today=date(2026, 11, 9),
                          fetch=lambda *args: rows if rows is not None else [row()])

    def state(self):
        with get_conn() as conn:
            return conn.execute("SELECT ilosc_dok,dokumenty_dostarczone,sekundy_ksiegowosc FROM statusy_miesieczne "
                                "WHERE firma_id=%s AND miesiac='2026-11'", (self.company,)).fetchone()

    def test_preview_is_read_only_and_apply_replaces_without_adding_or_resetting_status(self):
        self.assertTrue(self.run_job(apply=False)[0]['ok'])
        self.assertEqual(tuple(self.state()), (0, 1, 3600))
        with get_conn() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM import_history').fetchone()[0], 0)
        for _ in range(2):
            with get_conn() as conn:
                conn.execute("DELETE FROM app_settings WHERE klucz LIKE 'enova_document_count_checked_%%'")
            self.assertTrue(self.run_job()[0]['ok'])
            self.assertEqual(tuple(self.state()), (12, 1, 3600))
        with get_conn() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM import_history WHERE status='completed'").fetchone()[0], 2)

    def test_missing_source_data_preserves_existing_counts_and_records_failure(self):
        self.assertFalse(self.run_job(rows=[])[0]['ok'])
        self.assertEqual(self.state()[0], 0)
        with get_conn() as conn:
            self.assertEqual(conn.execute('SELECT status FROM import_history').fetchone()[0], 'failed')

    def test_duplicate_nip_mapping_is_rejected_and_explicit_zero_is_applied(self):
        with get_conn() as conn:
            duplicate = conn.execute("INSERT INTO firmy(nazwa,nip) VALUES ('Duplicate',%s) RETURNING id", (SOURCE['nip'],)).fetchone()[0]
        self.assertFalse(self.run_job()[0]['ok'])
        self.assertEqual(self.state()[0], 0)
        with get_conn() as conn:
            conn.execute('DELETE FROM firmy WHERE id=%s', (duplicate,))
        self.assertTrue(self.run_job(rows=[row(documents=0, bank=0)])[0]['ok'])
        self.assertEqual(self.state()[0], 0)

    def test_one_failed_database_does_not_prevent_other_client_import(self):
        other = self.make_company('Other', nip='1234567891')
        self.config['sources'].append({**SOURCE, 'database': 'ClientB', 'nip': '1234567891'})
        with get_conn() as conn:
            conn.execute("INSERT INTO statusy_miesieczne(firma_id,miesiac,etap) VALUES (%s,'2026-11','Wysłane wyniki')", (other,))
        def fetch(config, source, months):
            return [] if source['database'] == 'ClientA' else [row(nip=source['nip'])]
        results = run_import(self.config, apply=True, today=date(2026, 11, 9), fetch=fetch)
        self.assertEqual([result['ok'] for result in results], [False, True])
        self.assertEqual(self.state()[0], 0)
        with get_conn() as conn:
            self.assertEqual(conn.execute('SELECT ilosc_dok FROM statusy_miesieczne WHERE firma_id=%s', (other,)).fetchone()[0], 12)

    def test_disabled_import_cannot_write(self):
        self.config['enabled'] = False
        with self.assertRaises(ValueError):
            self.run_job()
        self.assertEqual(self.state()[0], 0)

    def test_overlapping_daily_job_cannot_write(self):
        with get_conn() as conn:
            conn.execute('SELECT pg_advisory_xact_lock(748209)')
            with self.assertRaisesRegex(ValueError, 'już uruchomiony'):
                self.run_job()
        self.assertEqual(self.state()[0], 0)

    def test_enova_zero_has_priority_over_physical_documents_in_reports(self):
        from app.reports.reports_logic import build_report
        with get_conn() as conn:
            conn.execute("INSERT INTO dokumenty(firma_id,data_wyst) VALUES (%s,'2026-11-09')", (self.company,))
        self.assertTrue(self.run_job(rows=[row(documents=0, bank=0)])[0]['ok'])
        self.assertEqual(build_report([self.company], ['2026-11'])[self.company]['2026-11']['dokumenty'], 0)
        with get_conn() as conn:
            self.assertEqual(conn.execute('SELECT source_name FROM monthly_document_imports WHERE firma_id=%s', (self.company,)).fetchone()[0], 'Enova: ClientA')


class AutomaticAccountingTypeTests(TestCase):
    def test_income_tax_labels_resolve_to_bookkeeping_types_for_enova(self):
        from app.integrations.enova.document_counts import resolve_source
        from app.integrations.enova.checking import checking_source
        for label in ('Skala podatkowa', 'Podatek liniowy'):
            with self.subTest(label=label):
                company = {'nazwa': 'Przykład', 'forma_opodatkowania': label}
                self.assertEqual(resolve_source(SOURCE, company)['accounting_type'], 'KPIR')
                self.assertEqual(checking_source(SOURCE, company)['accounting_type'], 'KPIR')
        self.assertEqual(resolve_source(SOURCE, {'forma_opodatkowania': 'Ryczałt',
                                                  'status_vat': 'Czynny'})['accounting_type'],
                         'RYCZALT')

    def test_combined_legal_form_is_a_fallback_but_explicit_accounting_form_has_priority(self):
        from app.integrations.enova.document_counts import resolve_source
        from app.integrations.enova.checking import checking_source
        company = {'forma_dzialalnosci':'Osoba fizyczna (KPiR)','forma_opodatkowania':''}
        self.assertEqual(resolve_source(SOURCE,company)['accounting_type'],'KPIR')
        self.assertEqual(checking_source(SOURCE,company)['accounting_type'], 'KPIR')
        company['forma_opodatkowania'] = 'Księgi rachunkowe'
        self.assertEqual(checking_source(SOURCE,company)['accounting_type'], 'KH')

    def test_cit_and_limited_company_labels_select_kh_for_enova(self):
        from app.integrations.enova.checking import checking_source
        from app.integrations.enova.document_counts import resolve_source

        for company in (
            {'forma_opodatkowania': 'CIT 9%'},
            {'forma_opodatkowania': 'CIT-9%'},
            {'forma_opodatkowania': 'CIT ESTOŃSKI'},
            {'forma_opodatkowania': 'CIT-9%/CIT ESTOŃSKI'},
            {'forma_dzialalnosci': 'Spółka z o.o.', 'forma_opodatkowania': ''},
        ):
            with self.subTest(company=company):
                self.assertEqual(resolve_source(SOURCE, company)['accounting_type'], 'KH')
                self.assertEqual(checking_source(SOURCE, company)['accounting_type'], 'KH')

    def test_saved_type_selects_bundled_query_without_repeating_configuration(self):
        from app.integrations.enova.document_counts import resolve_source
        for label, kind in [('KPiR', 'KPIR'), ('Księgi rachunkowe', 'KH'), ('Ryczałt', 'RYCZALT')]:
            with self.subTest(label=label):
                result = resolve_source({'database': 'client', 'nip': '1234567890'},
                                        {'forma_opodatkowania': label, 'status_vat': 'Czynny'})
                self.assertEqual(result['accounting_type'], kind)
                self.assertTrue(Path(result['count_query']).is_file())

    def test_ryczalt_requires_vat_status_when_company_marks_it_unknown(self):
        from app.integrations.enova.document_counts import resolve_source
        with self.assertRaisesRegex(ValueError, 'Uzupełnij status VAT firmy Przykład'):
            resolve_source(SOURCE, {'nazwa': 'Przykład', 'forma_opodatkowania': 'Ryczałt',
                                    'status_vat': 'Brak danych', 'vat_czynny': 0})

    def test_unsupported_type_and_mismatched_custom_query_do_not_guess(self):
        from app.integrations.enova.document_counts import resolve_source
        for source, label in [({}, 'Nieznana forma'),
                               ({'accounting_type': 'KPIR', 'count_query': 'custom.sql'}, 'Księgi rachunkowe')]:
            with self.subTest(label=label), self.assertRaises(ValueError):
                resolve_source(source, {'forma_opodatkowania': label})

    def test_cash_and_bank_positions_share_one_rounding(self):
        source = {'nip': SOURCE['nip'], 'accounting_type': 'KH'}
        value = {**row(documents=2, bank=1), 'pozycje_kasowe': 1, 'sprzedaz': 1, 'zakup': 0,
                 'rodzaje': {'SPR': 1, 'AMO': 1}}
        count, = validate_rows([value], source, ['2026-11'], 2)
        self.assertEqual(count.total, 3)
        self.assertEqual(sum(count.report_breakdown.values()), count.total)
        self.assertEqual(count.cash_transactions, 1)
        value.update(pozycje_bankowe=0, pozycje_kasowe=3)
        count, = validate_rows([value], {**source, 'accounting_type': 'KPIR'}, ['2026-11'], 2)
        self.assertEqual(count.report_breakdown, {'SPU': 1, 'ZR': 0, 'DW': 3})
