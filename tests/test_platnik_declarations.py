from datetime import datetime
import re
from unittest import TestCase
from unittest.mock import Mock, patch

from app.db.checking_storage import read_snapshot, save_snapshot
from app.db.dao_conn import get_conn
from app.integrations.platnik.declarations import REQUIRED, source_query, normalize, import_months, import_year, decoded_snapshot, read_year, fetch
from app.integrations.platnik.form_catalog import ADDITIONAL_MONTHLY, ANNUAL, MONTHLY, requirements
from app.integrations.platnik import links
from app.integrations.enova.accounting import list_accounting, declaration_entries
from tests.base import DbTestCase

NIP = '1234567890'
ROW = {'form': 'ZUS DRA', 'source_id': 1, 'payer_id': 7, 'nip': NIP, 'report_id': '01',
       'miesiac': '2026-11', 'employee_id': None, 'employee_name': None, 'raw_status': 'P', 'valid_link': 1}


class PlatnikDeclarationRulesTests(TestCase):
    def test_payer_catalogue_is_reused_only_for_an_identical_source_config_and_scope(self):
        connection = Mock()
        cursor = connection.cursor.return_value
        cursor.fetchmany.side_effect = [[(NIP, identity)] for identity in (7, 8, 9, 10)]
        config = {'server': 'fixture', 'database': 'platnik', 'username': 'readonly'}
        different_user = {**config, 'username': 'other'}
        other_nip = '9999999999'
        cache = links.PayerCatalogueCache()
        with patch.object(links, 'connect', return_value=connection), \
             patch.object(links, 'source_key', side_effect=['old', 'old', 'old', 'old', 'new']) as identity:
            reads = [(config, [NIP]), (config, [NIP]), (different_user, [NIP]),
                     (different_user, [NIP, other_nip]), (different_user, [NIP, other_nip])]
            payer_ids = [links.catalogue(settings, nips, payer_cache=cache)[1][NIP]
                         for settings, nips in reads]
        self.assertEqual(payer_ids, [[7], [7], [8], [9], [10]])
        self.assertEqual(identity.call_count, 5)
        self.assertEqual(cursor.execute.call_count, 4)

    def test_catalog_accepts_columns_documented_in_zus_1_6(self):
        cursor = Mock()
        metadata = [(table, col) for table, cols in REQUIRED.items() for col in cols]
        metadata += [(table, col) for table, cols in requirements(ADDITIONAL_MONTHLY).items()
                     if table != 'DOKUMENT' for col in cols]
        aliases = {('ZUSRCA', 'I_1_2OKRROZL'): 'I_1_2OKKROZL',
                   ('ZUSRSA', 'I_1_2OKRROZL'): 'I_1_2OKKROZL',
                   ('ZUSRZA', 'I_1_2OKRROZL'): 'I_1_2OKKROZL',
                   ('ZUSRPA', 'I_1_1IDRAPS'): 'I_1_11DRAPS'}
        cursor.fetchmany.return_value = [(table, aliases.get((table, col), col)) for table, col in metadata] + [
            ('DOKUMENT', 'ID_DOKUMENT'), ('UBEZP_ZUSRPA', 'III_A_5_1KODTYTUB'),
            ('ZUSZUA', 'V_1_1KODTYTUB'), ('ZUSZWUA', 'IV_1_1KODTYTUB')]
        query = source_query(cursor, {})
        self.assertIn('a.I_1_2OKKROZL', query)
        self.assertIn('a.I_1_11DRAPS', query)
        self.assertIn('u.III_A_5_1KODTYTUB', query)
        self.assertIn('a.V_1_1KODTYTUB', query)
        self.assertIn('a.IV_1_1KODTYTUB', query)
        self.assertIn('a.I_1_NIP', query)
        for code in ADDITIONAL_MONTHLY:
            self.assertIn("N'ZUS " + code + "'", query)

    def test_builtin_queries_bind_all_payer_nips_as_one_parameter(self):
        connection = Mock()
        cursor = connection.cursor.return_value
        cursor.fetchmany.side_effect = [
            [(table, col) for table, cols in REQUIRED.items() for col in cols] + [('DOKUMENT', 'ID_DOKUMENT')], []]
        cursor.description = [(name,) for name in ROW]
        nips = [f'{number:010}' for number in range(1000)]
        with patch('app.integrations.platnik.declarations.connect', return_value=connection):
            self.assertEqual(fetch({}, ['2026-11'], selected_nips=nips), [])
        sql, start, end, payers = cursor.execute.call_args.args
        self.assertEqual((start, end), ('2026-11-01', '2026-12-01'))
        self.assertEqual(sql.count('?'), 3)
        self.assertEqual(payers.count('<n>'), 1000)
        self.assertNotIn(nips[-1], sql)
        connection.close.assert_called_once()

    def test_source_metadata_validation_and_optional_status_do_not_guess_columns(self):
        cursor = Mock()
        metadata = [(table, col) for table, cols in REQUIRED.items() for col in cols] + [('DOKUMENT', 'ID_DOKUMENT')]
        cursor.fetchmany.return_value = metadata
        query = source_query(cursor, {})
        self.assertNotIn('d.STATUSPT', query)
        self.assertNotIn('__DRA_STATUS__', query)
        self.assertEqual(query.count('?'), 2)
        self.assertNotIn('__DOCUMENT_KEY__', query)
        self.assertNotIn('__RECORDS__', query)
        self.assertNotIn('__PERIOD_RESULT__', query)
        self.assertIn('d.ID_DOKUMENT', query)
        for code in MONTHLY:
            self.assertIn("N'ZUS " + code + "'", query)
        self.assertIn('a.XV_1_DATAWYPEL', query)
        self.assertNotIn('ZUSIWA', query)
        annual = source_query(cursor, {}, annual=True)
        self.assertIn('ZUSIWA', annual)
        self.assertIn('ZUSZSWA', annual)
        self.assertIn('AS rok', annual)
        self.assertNotIn('ZUSZUA', annual)
        cursor.fetchmany.return_value = metadata + [('DOKUMENT', 'STATUSPT')]
        self.assertIn('d.STATUSPT', source_query(cursor, {}))
        cursor.fetchmany.return_value = [(table, col) for table, col in metadata if (table, col) != ('DOKUMENT', 'ID_DOKUMENT')] + [('DOKUMENT', 'ID')]
        self.assertIn('d.ID = a.ID_DOKUMENT', source_query(cursor, {}))
        cursor.fetchmany.return_value = []
        with self.assertRaises(ValueError):
            source_query(cursor, {})

    def test_set_tables_expose_saved_status_and_receipt_metadata(self):
        cursor = Mock()
        metadata = [(table, col) for table, cols in REQUIRED.items() for col in cols]
        metadata += [('DOKUMENT', 'ID_DOKUMENT'), ('ZESTAW_DOKUM', 'ID_DOKUMENT'),
                     ('ZESTAW_DOKUM', 'ID_ZESTAW')]
        metadata += [('ZESTAW', column) for column in
                     ('ID', 'ID_PLATNIK', 'DATA_WYS', 'DATA_POTW', 'ID_POTW', 'STATUSPT')]
        cursor.fetchmany.return_value = metadata
        query = source_query(cursor, {})
        self.assertIn('FROM dbo.ZESTAW_DOKUM zd', query)
        self.assertIn('JOIN dbo.ZESTAW z ON z.ID=zd.ID_ZESTAW', query)
        self.assertIn('zd.ID_DOKUMENT=a.ID_DOKUMENT', query)
        self.assertIn('z.ID_PLATNIK=a.ID_PLATNIK', query)
        self.assertIn('set_info.filing_status_raw AS filing_status_raw', query)
        self.assertIn('set_info.sent_at AS sent_at', query)
        self.assertIn('set_info.upo AS upo', query)
        self.assertIn('set_info.upo_at AS upo_at', query)
        self.assertIn('ORDER BY z.DATA_WYS DESC, z.ID DESC', query)
        self.assertIn('r.filing_status_raw,r.sent_at,r.upo,r.upo_at,', query)

    def test_saved_upo_proves_acceptance_and_preserves_receipt_number_and_date(self):
        row = {**ROW, 'filing_status_raw': 'X', 'sent_at': datetime(2026, 11, 20, 10, 30),
               'upo': 'RECEIPT-123', 'upo_at': datetime(2026, 11, 21, 12, 0)}
        entry = normalize([row], ['2026-11'], [NIP])[NIP]['2026-11'][0]
        self.assertEqual(entry['status'], 'accepted')
        self.assertEqual(entry['status_text'], 'Potwierdzony (UPO)')
        self.assertEqual(entry['filing_status_raw'], 'X')
        self.assertEqual(entry['sent_at'], '2026-11-20T10:30:00')
        self.assertEqual(entry['upo'], 'RECEIPT-123')
        self.assertEqual(entry['upo_at'], '2026-11-21T12:00:00')

    def test_sent_date_without_upo_shows_sent_and_keeps_unmapped_source_code(self):
        row = {**ROW, 'filing_status_raw': '400', 'sent_at': '2026-11-20T10:30:00'}
        entry = normalize([row], ['2026-11'], [NIP])[NIP]['2026-11'][0]
        self.assertEqual(entry['status'], 'sent')
        self.assertEqual(entry['status_text'], 'Wysłany — brak UPO w Płatniku')
        self.assertEqual(entry['filing_status_raw'], '400')
        self.assertEqual(entry['sent_at'], '2026-11-20T10:30:00')
        self.assertEqual(entry['upo'], '')
        explicit = normalize([{**row, 'filing_status': 'rejected'}], ['2026-11'], [NIP])[NIP]['2026-11'][0]
        self.assertEqual(explicit['status'], 'rejected')

    def test_corrections_are_preserved_and_source_code_is_not_proof_of_acceptance(self):
        records = normalize([ROW, {**ROW, 'source_id': 2, 'report_id': '02'}], ['2026-11'], [NIP])
        entries = records[NIP]['2026-11']
        self.assertEqual([entry['report_id'] for entry in entries], ['01', '02'])
        self.assertEqual(entries[0]['raw_status'], 'P')
        self.assertEqual(entries[0]['status'], 'unknown')
        self.assertIsNone(entries[0]['sent_at'])
        self.assertEqual(entries[0]['upo'], '')
        self.assertIsNone(entries[0]['upo_at'])
        for changed in ({'miesiac': None}, {'valid_link': 0}, {'payer_id': 8},
                        {'source_id': 2, 'employee_id': 2, 'employee_name': ''}):
            with self.assertRaises(ValueError):
                normalize([ROW, {**ROW, **changed}], ['2026-11'], [NIP])

    def test_every_standard_form_and_registration_identity_is_supported(self):
        for index, code in enumerate(MONTHLY | ADDITIONAL_MONTHLY, 1):
            row = {**ROW, 'form': 'ZUS ' + code, 'source_id': index,
                   'employee_id': 12, 'employee_name': 'Test Person'}
            entry = normalize([row], ['2026-11'], [NIP])[NIP]['2026-11'][0]
            self.assertEqual(entry['form'], 'ZUS ' + code)
            self.assertEqual(entry['employee_id'], '12')
        for code in ANNUAL:
            row = {**ROW, 'form': 'ZUS ' + code, 'rok': '2025'}
            entry = normalize([row], ['2025'], [NIP], annual=True)[NIP]['2025'][0]
            self.assertEqual(entry['reporting_year'], '2025')
            with self.assertRaises(ValueError):
                normalize([row], ['2026'], [NIP], annual=True)


class PlatnikDeclarationSnapshotTests(DbTestCase):
    def setUp(self):
        super().setUp()
        with get_conn() as conn:
            self.admin = conn.execute('SELECT id FROM pracownicy WHERE is_admin=1').fetchone()[0]
        self.company = self.make_company('Company A', nip=NIP)
        self.other = self.make_company('Company B', nip='9999999999')

    def import_rows(self, rows):
        with patch('app.integrations.platnik.declarations.load', return_value={'enabled': False}), \
             patch('app.integrations.platnik.declarations.fetch', return_value=rows):
            return import_months(['2026-10', '2026-11'], company_ids=[self.company])

    def test_contributions_display_and_filter_individual_civil_partners(self):
        from app.accounting.accounting_ui import AccountingPage
        from app.db.dao_companies import save_partner

        civil = self.make_company('Firma s.c.', nip='6666666666', forma_dzialalnosci='Spółka cywilna')
        save_partner(civil, {'imie_pierwsze': 'Anna', 'nazwisko': 'Test', 'nip': '777-777-77-77'})
        save_partner(civil, {'imie_pierwsze': 'Jan', 'nazwisko': 'Próba', 'nip': '8888888888'})
        page = AccountingPage(self.admin, department='payroll')
        self.addCleanup(page.close)
        month = page.month.monthText()
        selector = page.report_selectors['payroll']
        selector.setCurrentIndex(selector.findData('contributions'))
        reports = list_accounting(self.admin, month)
        civil_row = next(row for row in reports if row['id'] == civil)
        civil_row['platnik_declarations'] = {
            'declarations': [
                {'form': 'ZUS DRA', 'source_system': 'platnik', 'payer_nip': nip, 'status': 'unknown'}
                for nip in ('6666666666', '7777777777', '8888888888')
            ],
            'contributions': {
                '6666666666': {'company': {'amounts': {'health': '300.00'}}},
                '7777777777': {'owner': {'amounts': {'health': '100.00'}}},
                '8888888888': {'owner': {'amounts': {'health': '200.00'}}},
            },
        }
        page.render(reports, month)
        page.search.setText('Firma s.c.')
        table = page.contribution_table
        self.assertEqual({table.item(i, 0).text(): table.item(i, 2).text() for i in range(table.rowCount())},
                         {'Firma s.c.': '300,00', 'Firma s.c. — Anna Test': '100,00', 'Firma s.c. — Jan Próba': '200,00'})
        page.contribution_scope.setCurrentIndex(page.contribution_scope.findData('owner'))
        self.assertEqual({(table.item(i, 0).text(), table.item(i, 1).text()) for i in range(table.rowCount())},
                         {('Firma s.c. — Anna Test', '7777777777'), ('Firma s.c. — Jan Próba', '8888888888')})
        page.search.setText('Anna 7777777777')
        self.assertEqual(table.rowCount(), 1)
        self.assertEqual(table.item(0, 0).text(), 'Firma s.c. — Anna Test')
        page.search.setText('Firma s.c.')
        page.contribution_scope.setCurrentIndex(page.contribution_scope.findData('company'))
        self.assertEqual(table.rowCount(), 1)
        self.assertEqual(table.item(0, 0).text(), 'Firma s.c.')
        selector.setCurrentIndex(selector.findData('form:DRA'))
        table = page.declaration_tables['payroll']
        self.assertEqual({table.item(i, 0).text() for i in range(table.rowCount())},
                         {'Firma s.c.', 'Firma s.c. — Anna Test', 'Firma s.c. — Jan Próba'})
        page.search.setText('Anna 7777777777')
        self.assertEqual(table.rowCount(), 1)
        self.assertEqual(table.item(0, 0).text(), 'Firma s.c. — Anna Test')

    def test_scheduled_reads_share_payer_candidates_but_keep_independent_results(self):
        from app.integrations.platnik.declarations import worker_job

        connection = Mock()
        cursor = connection.cursor.return_value
        cursor.fetchmany.return_value = [(NIP, 7), ('9999999999', 8)]
        config = {'enabled': True, 'server': 'fixture', 'database': 'platnik'}
        annual = {**ROW, 'form': 'ZUS IWA', 'rok': '2026'}
        with patch.object(links, 'connect', return_value=connection), \
             patch.object(links, 'source_key', return_value='fixture-db') as identity, \
             patch.object(links, 'registry_available', return_value=False) as registry, \
             patch('app.integrations.platnik.declarations.datetime') as clock, \
             patch('app.integrations.platnik.declarations.load', return_value=config) as load_config, \
             patch('app.integrations.platnik.declarations.fetch',
                   side_effect=[[ROW], ValueError('Poprzedni rok niedostępny'), [annual]]) as read, \
             patch('app.integrations.platnik.insurance.refresh', return_value=('unavailable', {})) as refresh:
            clock.now.return_value = datetime(2026, 12, 1)
            with self.assertRaisesRegex(ValueError, '2025: Poprzedni rok niedostępny'):
                worker_job()
        cursor.execute.assert_called_once()
        self.assertEqual(cursor.execute.call_args.args[0], links.PAYER_CANDIDATES)
        self.assertEqual(load_config.call_count, 3)
        self.assertEqual(identity.call_count, 3)
        registry.assert_called_once()
        refresh.assert_called_once()
        self.assertEqual([call.args[1] for call in read.call_args_list], [['2026-11', '2026-12'], ['2025'], ['2026']])
        self.assertTrue(all(call.kwargs['expected_source'] == 'fixture-db' for call in read.call_args_list))
        with get_conn() as conn:
            monthly = decoded_snapshot(read_snapshot(conn, 'platnik_declarations', self.company, '2026-11'))
            yearly = decoded_snapshot(read_snapshot(conn, 'platnik_declarations', self.company, '2026'))
        self.assertEqual(monthly['declarations'][0]['form'], 'ZUS DRA')
        self.assertEqual(yearly['declarations'][0]['form'], 'ZUS IWA')

    def test_ambiguous_registry_keeps_old_company_data_and_reports_partial_import(self):
        from app.integrations.platnik.insurance import SOURCE
        from app.services.checking_refresh import run_now

        first = (NIP, 7, 12, '0590', 0, 0, '2026-01-01', None)
        second = ('9999999999', 8, 13, '0570', 0, 0, '2026-03-01', None)
        with get_conn() as conn:
            save_snapshot(conn, SOURCE, self.company, '', 'previous registry')
        with patch('app.integrations.platnik.declarations.load', return_value={'enabled': True, 'server': 'fixture'}), \
             patch('app.integrations.platnik.links.catalogue',
                   return_value=('fixture', {NIP: [7], '9999999999': [8]}, {}, False)), \
             patch('app.integrations.platnik.declarations.fetch', return_value=[ROW]), \
             patch('app.integrations.platnik.insurance.fetch_periods',
                   return_value=[first, (NIP, 7, 14, *first[3:]), second]):
            result = run_now(self.admin, 'platnik_declarations', [self.company, self.other], '2026-11')
        self.assertEqual(result['state'], 'partial')
        company, other = result['results']
        self.assertFalse(company['ok'])
        self.assertTrue(company['monthly_imported'])
        self.assertIn('Kilka kartotek', company['error'])
        self.assertTrue(other['ok'])
        with get_conn() as conn:
            self.assertEqual(read_snapshot(conn, SOURCE, self.company), 'previous registry')
            self.assertEqual(decoded_snapshot(read_snapshot(conn, SOURCE, self.other))['periods'][0]['code'], '057000')
            self.assertEqual(len(decoded_snapshot(read_snapshot(conn, 'platnik_declarations', self.company, '2026-11'))['declarations']), 1)

    def test_encrypted_company_snapshot_does_not_replace_enova_or_unselected_company(self):
        with get_conn() as conn:
            save_snapshot(conn, 'enova_checking', self.company, '2026-11', {'declarations': [
                {'department': 'payroll', 'form': 'PIT-11', 'status': 'prepared'}]})
            save_snapshot(conn, 'platnik_declarations', self.other, '2026-11', 'unchanged')
        # Select only A when reading its snapshot; B's unrelated payload is not accessed.
        self.import_rows([ROW, {**ROW, 'source_id': 2, 'form': 'ZUS RCA', 'employee_id': 12, 'employee_name': 'Test Person'}])
        with get_conn() as conn:
            stored = read_snapshot(conn, 'platnik_declarations', self.company, '2026-11')
            other = read_snapshot(conn, 'platnik_declarations', self.other, '2026-11')
            enova = read_snapshot(conn, 'enova_checking', self.company, '2026-11')
        self.assertNotIn('Test Person', stored)
        self.assertEqual(len(decoded_snapshot(stored)['declarations']), 2)
        self.assertEqual(other, 'unchanged')
        self.assertEqual(enova['declarations'][0]['form'], 'PIT-11')
        with patch('app.integrations.enova.accounting.assigned_company_ids', return_value={self.company}):
            row = list_accounting(self.admin, '2026-11')[0]
        self.assertEqual({entry['form'] for entry in declaration_entries(row, 'payroll')}, {'PIT-11', 'ZUS DRA', 'ZUS RCA'})

    def test_explicit_selection_reads_dra_and_rca_when_automatic_import_is_disabled(self):
        rows = [ROW,{**ROW,'source_id':2,'form':'ZUS RCA','employee_id':12,'employee_name':'Test Person'}]
        with patch('app.integrations.platnik.declarations.load',return_value={'enabled':False,'declarations_enabled':False}), \
             patch('app.integrations.platnik.declarations.fetch',return_value=rows) as read:
            result = import_months(['2026-11'],company_ids=[self.company])
            self.assertEqual(result['documents'],2)
            self.assertEqual(result['mode'],'applied')
            self.assertEqual(import_months(['2026-11'])['mode'],'disabled')
            self.assertEqual(read.call_count,1)
        with get_conn() as conn:
            stored = read_snapshot(conn, 'platnik_declarations', self.company, '2026-11')
        self.assertEqual({entry['form'] for entry in decoded_snapshot(stored)['declarations']},{'ZUS DRA','ZUS RCA'})

    def test_monthly_snapshot_exposes_only_company_and_matched_owner_amounts(self):
        rca = {**ROW, 'form': 'ZUS RCA', 'employee_name': 'Test Person', 'employee_id': 12,
               'source_id': 2, 'contribution_health': '90.01'}
        rows = [{**ROW, 'contribution_health': '100.00'}, rca,
                {**rca, 'source_id': 3, 'employee_id': 13, 'contribution_health': '999.00'}]
        with patch('app.integrations.platnik.declarations.load', return_value={'enabled': True, 'server': 'fixture'}), \
             patch('app.integrations.platnik.links.catalogue',
                   return_value=('fixture', {NIP: [7]}, {(NIP, 7): [{'person_id': 12}]}, True)), \
             patch('app.integrations.platnik.declarations.fetch', return_value=rows), \
             patch('app.integrations.platnik.insurance.refresh', return_value=('applied', {})):
            result = import_months(['2026-11'], company_ids=[self.company])
        self.assertEqual(result['documents'], 3)
        with patch('app.integrations.enova.accounting.assigned_company_ids', return_value={self.company}):
            snapshot = list_accounting(self.admin, '2026-11')[0]['platnik_declarations']
        reports = snapshot['contributions'][NIP]
        self.assertEqual(reports['company']['amounts'], {'health': '100.00'})
        self.assertEqual(reports['owner']['amounts'], {'health': '90.01'})
        self.assertTrue(all('contribution_amounts' not in entry for entry in snapshot['declarations']))

    def test_failed_read_and_duplicate_nip_preserve_previous_snapshot(self):
        self.import_rows([ROW])
        with get_conn() as conn:
            before = read_snapshot(conn, 'platnik_declarations', self.company, '2026-11')
        with self.assertRaises(ValueError):
            self.import_rows([{**ROW, 'valid_link': 0}])
        with get_conn() as conn:
            after = read_snapshot(conn, 'platnik_declarations', self.company, '2026-11')
        self.assertEqual(before, after)
        # Normal company saves merge by NIP; model an actual legacy duplicate.
        with get_conn() as conn:
            conn.execute('UPDATE firmy SET nip=%s WHERE id=%s', (NIP, self.other))
            self.assertEqual(conn.execute('SELECT count(*) FROM firmy WHERE nip=%s', (NIP,)).fetchone()[0], 2)
        result = self.import_rows([ROW])
        self.assertEqual(result['mode'], 'failed')
        self.assertEqual(result['declaration_link_errors'][self.company], 'BiuroPayerAmbiguous')
        with get_conn() as conn:
            self.assertEqual(read_snapshot(conn, 'platnik_declarations', self.company, '2026-11'), before)

    def test_annual_reads_use_reporting_year_and_yearly_obligations_without_changing_office_filings(self):
        from app.db.dao_year_end import save_company_year_declarations
        save_company_year_declarations(self.company, {2025: ['ZUS IWA']}, self.admin)
        rows = [{**ROW, 'form': 'ZUS IWA', 'rok': '2025'},
                {**ROW, 'form': 'ZUS ZSWA', 'rok': '2025', 'source_id': 2}]
        with patch('app.integrations.platnik.declarations.load', return_value={'enabled': False}), \
             patch('app.integrations.platnik.declarations.fetch', return_value=rows) as fetch:
            import_year(2025, company_ids=[self.company])
        fetch.assert_called_once_with({'enabled': False}, ['2025'], annual=True, selected_nips={NIP: self.company})
        with get_conn() as conn:
            self.assertIsNone(read_snapshot(conn, 'platnik_declarations', self.company, '2025-12'))
            stored = decoded_snapshot(read_snapshot(conn, 'platnik_declarations', self.company, '2025'))
        self.assertEqual(len(stored['declarations']), 2)
        payload = read_year(self.admin, 2025)
        company = next(company for company in payload['companies'] if company['id'] == self.company)
        self.assertEqual(company['forms'], ['IWA'])
        self.assertEqual([entry['form'] for entry in company['declarations']], ['ZUS IWA'])
        from app.accounting.annual_zus_ui import AnnualZusPanel
        panel = AnnualZusPanel(self.admin)
        self.addCleanup(panel.close)
        panel.payload = payload
        panel.set_filter('IWA', '')
        self.assertEqual(panel.table.rowCount(), 1)
        panel.set_filter('ZSWA', '')
        self.assertEqual(panel.table.rowCount(), 0)
        with get_conn() as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM zakonczenie_roku WHERE firma_id=%s', (self.company,)).fetchone()[0], 0)


class PlatnikSourceSqlTests(DbTestCase):
    """Execute shipped joins/ranges against PostgreSQL with explicit dialect conversion.

    This does not establish native SQL Server compatibility.
    """
    def setUp(self):
        super().setUp()
        self.metadata = [(table, col) for table, cols in REQUIRED.items() for col in cols]
        self.metadata += [('DOKUMENT', 'ID_DOKUMENT'), ('DOKUMENT', 'STATUSPT')]
        with get_conn() as conn:
            for table in REQUIRED:
                cols = [col for name, col in self.metadata if name == table]
                declarations = [col + (' int' if col.startswith('ID_') else ' text') for col in cols]
                conn.execute('CREATE TABLE ' + table + '(' + ','.join(declarations) + ')')

    def query(self, conn, annual=False):
        cursor = Mock()
        cursor.fetchmany.return_value = self.metadata
        sql = source_query(cursor, {}, annual=annual)
        # The conversion helper rejects malformed dates just like TRY_CONVERT.
        conn.execute("""CREATE OR REPLACE FUNCTION pg_temp.try_date(value text, fmt text) RETURNS date
            LANGUAGE plpgsql AS $$ BEGIN RETURN to_date(value,fmt); EXCEPTION WHEN others THEN RETURN NULL; END $$""")
        sql = re.sub(r'CONVERT\(nvarchar\(\d+\),\s*(a\.[A-Z0-9_]+|d\.STATUSPT|child_d\.STATUSPT)(?:,23)?\)', r'CAST(\1 AS varchar)', sql)
        sql = sql.replace('CONVERT(char(7),r.reporting_date,120)', "to_char(r.reporting_date,'YYYY-MM')")
        sql = sql.replace('CONVERT(char(4),r.reporting_date,112)', "to_char(r.reporting_date,'YYYY')")
        sql = sql.replace('TRY_CONVERT(date,r.source_period,23)', "pg_temp.try_date(r.source_period,'YYYY-MM-DD')")
        sql = sql.replace("TRY_CONVERT(date,r.compact_period + N'0101',112)", "pg_temp.try_date(r.compact_period || '0101','YYYYMMDD')")
        sql = sql.replace("TRY_CONVERT(date,RIGHT(r.compact_period,4) + LEFT(r.compact_period,2) + N'01',112)",
                          "pg_temp.try_date(RIGHT(r.compact_period,4) || LEFT(r.compact_period,2) || '01','YYYYMMDD')")
        sql = sql.replace("r.compact_period NOT LIKE N'%[^0-9]%'", "r.compact_period ~ '^[0-9]+$'")
        sql = re.sub(r'nvarchar\(\d+\)', 'varchar', sql)
        sql = sql.replace('CAST(NULL AS datetime)', 'CAST(NULL AS timestamp)')
        sql = sql.replace('LEN(', 'length(').replace("N'", "'").replace('dbo.', '').replace(' + ', ' || ').replace('?', '%s')
        bounds = ('2025-01-01', '2026-01-01') if annual else ('2026-06-01', '2026-07-01')
        return [dict(row) for row in conn.execute(sql, bounds).fetchall()]

    def test_monthly_and_registration_joins_use_correct_period_and_exclusive_end(self):
        with get_conn() as conn:
            conn.execute("INSERT INTO DOKUMENT(ID_DOKUMENT,ID_PLATNIK,STATUSPT) VALUES (1,7,'P'),(10,7,'N'),(11,7,'N')")
            conn.execute("INSERT INTO DOKUMENT(ID_DOKUMENT,ID_PLATNIK,ID_DOK_NAD,STATUSPT) VALUES (2,7,1,'N'),(3,7,1,'P')")
            conn.execute("INSERT INTO ZUSRSA(ID_DOKUMENT,ID_PLATNIK,II_1_NIP,I_1_2OKRROZL,I_1_1IDRAPS) VALUES (1,7,%s,'06/2026','02')", (NIP,))
            conn.execute("INSERT INTO UBEZP_ZUSRSA(ID_DOKUMENT,ID_DOK_NAD,ID_PLATNIK,ID_UBEZPIECZONY,III_A_2_IMIEPIERW,III_A_1_NAZWISKO) "
                         "VALUES (2,1,7,20,'Anna','A'),(3,1,7,21,'Jan','B')")
            conn.execute("INSERT INTO ZUSZUA(ID_DOKUMENT,ID_PLATNIK,II_1_NIP,ID_UBEZPIECZONY,III_6_IMIEPIERW,III_5_NAZWISKO,XV_1_DATAWYPEL) "
                         "VALUES (10,7,%s,20,'Anna','A','2026-06-01')", (NIP,))
            conn.execute("INSERT INTO ZUSZWUA(ID_DOKUMENT,ID_PLATNIK,II_1_NIP,ID_UBEZPIECZONY,III_6_IMIEPIERW,III_5_NAZWISKO,VI_1_DATAWYPEL) "
                         "VALUES (11,7,%s,20,'Anna','A','2026-07-01')", (NIP,))
            rows = self.query(conn)
        self.assertEqual(len(rows), 4)
        self.assertEqual({row['form'] for row in rows}, {'ZUS RSA', 'ZUS ZUA'})
        self.assertEqual({row['miesiac'] for row in rows}, {'2026-06'})
        entries = normalize(rows, ['2026-06'], [NIP])[NIP]['2026-06']
        self.assertEqual({entry['employee_id'] for entry in entries if entry['employee_id']}, {'20', '21'})
        self.assertEqual(next(entry['raw_status'] for entry in entries if entry['form'] == 'ZUS RSA' and entry['employee_id'] == '20'), 'N')

    def test_annual_query_uses_declared_year_and_rejects_cross_payer_child(self):
        with get_conn() as conn:
            conn.execute("INSERT INTO DOKUMENT(ID_DOKUMENT,ID_PLATNIK) VALUES (1,7),(2,7)")
            conn.execute("INSERT INTO ZUSIWA(ID_DOKUMENT,ID_PLATNIK,II_1_NIP,I_1_2OKRINFOR,I_1_1IDINFOR) VALUES (1,7,%s,'2025','01')", (NIP,))
            conn.execute("INSERT INTO ZUSZSWA(ID_DOKUMENT,ID_PLATNIK,II_1_NIP,I_1_2OKRESZGL,I_1_1IDZGLOSZ) VALUES (2,7,%s,'2025','02')", (NIP,))
            conn.execute("INSERT INTO UBEZP_ZUSZSWA(ID_DOKUMENT,ID_DOK_NAD,ID_PLATNIK,ID_UBEZPIECZONY,III_A_8_IMIEPIERW,III_A_7_NAZWISKO) "
                         "VALUES (3,2,8,20,'Wrong','Payer')")
            rows = self.query(conn, annual=True)
        self.assertEqual({row['rok'] for row in rows}, {'2025'})
        self.assertEqual({row['form'] for row in rows}, {'ZUS IWA', 'ZUS ZSWA'})
        with self.assertRaises(ValueError):
            normalize(rows, ['2025'], [NIP], annual=True)
