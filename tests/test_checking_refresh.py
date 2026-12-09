import os
from unittest import TestCase
from unittest.mock import Mock,patch
from uuid import uuid4
from cryptography.fernet import Fernet
from tests.base import DbTestCase
from app.db.checking_storage import read_snapshot, save_snapshot
from app.db.dao_conn import get_conn
from app.db.dao_app_settings import get_setting
from app.services.checking_refresh import (
    _save, enqueue, latest, process_next, recover_interrupted, retry_request, run_now,
)
from app.integrations.enova.checking import CheckingBusy


class CheckingRefreshUiTests(TestCase):
    def test_disconnect_keeps_polling_the_submitted_request(self):
        from app.accounting.refresh_ui import CheckingRefreshControls
        from app.remote.client import OfficeConnectionLost

        control = CheckingRefreshControls(1, lambda: [], lambda: [], lambda _: '2026-11', Mock())
        self.addCleanup(control.close)
        with patch.object(control, 'poll') as poll, patch.object(control.writer, 'submit') as submit:
            control.submit('platnik', [2], '2026-11')
            request_id = control._request_id
            submit.call_args.args[2](OfficeConnectionLost('Connection lost'))
            control.loaded(None)
            self.assertTrue(control.timer.isActive())
            self.assertFalse(control.buttons['platnik'].isEnabled())
            self.assertEqual(control._request_id, request_id)
            poll.assert_called_once()
            control.loaded({'id': request_id, 'kind': 'platnik', 'state': 'completed', 'company_ids': [2],
                            'period': '2026-11'})
            self.assertFalse(control.timer.isActive())
            self.assertTrue(control.buttons['platnik'].isEnabled())
            control.refresh_view.assert_called_once()


class CheckingRefreshTests(DbTestCase):
    def setUp(self):
        super().setUp()
        with get_conn() as conn:
            self.admin = conn.execute('SELECT id FROM pracownicy WHERE is_admin=1').fetchone()[0]
        self.company = self.make_company('A',nip='1112223344',forma_opodatkowania='KPiR')
        self.other = self.make_company('B',nip='2223334455',forma_opodatkowania='KPiR')
        self.config = {'enabled':False,'sources':[{'nip':'1112223344','database':'A'}, {'nip':'2223334455','database':'B'}]}

    def test_selection_permissions_duplicate_clicks_and_reauthorization_before_execution(self):
        first = enqueue(self.admin,'enova',[self.company],'2026-11')
        self.assertEqual(enqueue(self.admin,'enova',[self.company,self.company],'2026-11')['id'],first['id'])
        with patch('app.services.checking_refresh.assigned_company_ids',return_value={self.company}):
            with self.assertRaises(PermissionError):
                enqueue(self.admin,'enova',[self.company,self.other],'2026-11')
        with patch('app.services.checking_refresh.require_access',side_effect=PermissionError('Dostęp odebrany')), \
             patch('app.integrations.enova.checking.run_checking_import') as importer:
            result = process_next()
        self.assertEqual(result['state'],'failed')
        self.assertIn('Dostęp odebrany',latest(self.admin)['error'])
        importer.assert_not_called()

    def test_enova_refresh_only_selected_firm_selected_month_and_previous_without_billing_changes(self):
        with get_conn() as conn:
            for fid in (self.company,self.other):
                conn.execute("INSERT INTO statusy_miesieczne(firma_id,miesiac,ilosc_dok,etap) VALUES (%s,'2026-11',77,'Brak')",(fid,))
            save_snapshot(conn, 'enova_checking', self.other, '2026-11', {'old': True})
        def fetch(config,source,months,*,result_kind):
            return [{'nip':source['nip'],'miesiac':month,'dokumenty':1,'pozycje_bankowe':0,'rodzaje':{'AMO':1}} for month in months]
        with patch('app.integrations.enova.connection_settings.load_connection',return_value=self.config), \
             patch('app.integrations.enova.checking.fetch_counts',side_effect=fetch) as remote:
            for _ in range(2):
                enqueue(self.admin,'enova',[self.company],'2026-11')
                self.assertEqual(process_next()['state'],'completed')
            self.assertEqual(remote.call_count,2)  # Explicit refresh bypasses daily checking deduplication.
            self.assertEqual(remote.call_args.args[1]['database'],'A')
            self.assertEqual(remote.call_args.args[2],['2026-10','2026-11'])
        self.assertFalse(self.config['enabled'])
        with get_conn() as conn:
            self.assertEqual(read_snapshot(conn, 'enova_checking', self.other, '2026-11'), {'old': True})
        self.assertIsNone(get_setting(f'enova_checking_checked_{self.company}'))
        self.assertIsNone(get_setting('worker_enova_completed'))
        with get_conn() as conn:
            self.assertEqual([tuple(row) for row in conn.execute('SELECT ilosc_dok,etap FROM statusy_miesieczne WHERE firma_id=ANY(%s)',([self.company,self.other],))],[(77,'Brak'),(77,'Brak')])

    def test_busy_source_requeues_and_worker_restart_recovers_interrupted_read(self):
        value = enqueue(self.admin,'enova',[self.company],'2026-11')
        with patch('app.integrations.enova.connection_settings.load_connection',return_value=self.config), \
             patch('app.integrations.enova.checking.run_checking_import',side_effect=CheckingBusy('busy')):
            self.assertEqual(process_next()['state'],'queued')
        value.update(state='running')
        _save(value)
        recover_interrupted()
        self.assertEqual(latest(self.admin)['state'],'queued')

    def test_status_poll_recovers_direct_read_only_after_executor_releases_lock(self):
        def interrupt(value, stop):
            recover_interrupted()
            self.assertEqual(latest(self.admin)['state'], 'running')
            raise SystemExit()

        with patch('app.services.checking_refresh._execute', side_effect=interrupt):
            with self.assertRaises(SystemExit):
                run_now(self.admin, 'enova', [self.company], '2026-11')

        result = latest(self.admin)
        self.assertEqual(result['state'], 'failed')
        self.assertIn('przerwane', result['error'])
        self.assertTrue(result['finished_at'])
        with get_conn() as conn:
            row = conn.execute('SELECT state, finished_at FROM checking_requests WHERE id=%s',
                               (result['id'],)).fetchone()
        self.assertEqual(row['state'], 'failed')
        self.assertIsNotNone(row['finished_at'])

    def test_explicit_request_id_polls_the_same_read_and_is_scoped_to_its_actor(self):
        request_id = uuid4().hex

        def finish(value, stop):
            enqueue(self.admin, 'enova', [self.other], '2026-11')
            self.assertEqual(latest(self.admin)['company_ids'], [self.other])
            self.assertEqual(latest(self.admin, request_id=request_id)['state'], 'running')
            return [{'company_id': self.company, 'ok': True}]

        with patch('app.services.checking_refresh._execute', side_effect=finish) as execute:
            result = run_now(self.admin, 'enova', [self.company], '2026-11', request_id=request_id)
            self.assertEqual(latest(self.admin, request_id=request_id), result)
            self.assertEqual(run_now(self.admin, 'enova', [self.company], '2026-11', request_id=request_id), result)
            execute.assert_called_once()
        with patch('app.services.checking_refresh.require_access'):
            self.assertIsNone(latest(self.admin + 100, request_id=request_id))

    def test_worker_recovers_interrupted_retry_of_direct_read(self):
        with patch('app.services.checking_refresh._execute', side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                run_now(self.admin, 'enova', [self.company], '2026-11')
            recover_interrupted()
            failed = latest(self.admin)
            self.assertEqual(failed['state'], 'failed')
            self.assertEqual(retry_request(failed['id'], self.admin)['state'], 'queued')
            with self.assertRaises(SystemExit):
                process_next()

        recover_interrupted()
        self.assertEqual(latest(self.admin)['state'], 'queued')

    def test_missing_mapping_is_reported_without_stopping_next_selected_company(self):
        config = {**self.config,'sources':self.config['sources'][1:]}
        enqueue(self.admin,'enova',[self.company,self.other],'2026-11')
        with patch('app.integrations.enova.connection_settings.load_connection',return_value=config), \
             patch('app.integrations.enova.checking.run_checking_import',return_value=[{'ok':True}]) as importer:
            self.assertEqual(process_next()['state'],'partial')
        self.assertEqual(importer.call_args.args[0]['sources'],config['sources'])
        result = latest(self.admin)
        self.assertEqual([row['company_id'] for row in result['results']],[self.company,self.other])
        self.assertEqual([row['ok'] for row in result['results']],[False,True])

    def test_successful_documents_with_failed_hr_are_reported_as_partial(self):
        enqueue(self.admin, 'enova', [self.company], '2026-11')
        with patch('app.integrations.enova.connection_settings.load_connection', return_value=self.config), \
             patch('app.integrations.enova.checking.run_checking_import',
                   return_value=[{'ok': True, 'hr_failed': True}]):
            self.assertEqual(process_next()['state'], 'partial')
        self.assertTrue(latest(self.admin)['results'][0]['hr_failed'])

    def test_selected_ezla_uses_shared_credentials_and_leaves_other_payers_untouched(self):
        config = {'enabled':False,'companies':[self.company,self.other]}
        enqueue(self.admin,'ezla',[self.company],'2026-11')
        with patch.dict(os.environ,{'BIO_ENCRYPTION_KEY':Fernet.generate_key().decode()}), \
             patch('app.integrations.ezla.settings.load_settings',return_value=config), \
             patch('app.integrations.ezla.sync.load_settings',return_value=dict(config)), \
             patch('app.integrations.ezla.sync.credentials',return_value=('login','secret','zip')), \
             patch('app.integrations.ezla.sync.fetch_reports',return_value=[]) as fetch:
            self.assertEqual(process_next()['state'],'completed')
        fetch.assert_called_once()
        self.assertEqual(fetch.call_args.args[0],'1112223344')
        with get_conn() as conn:
            self.assertIsNotNone(read_snapshot(conn, 'ezla_sync', self.company))
            self.assertIsNone(read_snapshot(conn, 'ezla_sync', self.other))

    def test_monthly_platnik_declarations_use_selected_companies_and_previous_month(self):
        enqueue(self.admin, 'platnik_declarations', [self.company], '2026-01')
        with patch('app.integrations.platnik.declarations.import_months', return_value={
                'mode': 'applied', 'months': ['2025-12', '2026-01']}) as importer:
            self.assertEqual(process_next()['state'], 'completed')
        importer.assert_called_once_with(['2025-12', '2026-01'], company_ids=[self.company])

    def test_annual_platnik_uses_requested_year_without_monthly_coercion(self):
        enqueue(self.admin, 'platnik_annual', [self.company], 2025)
        with patch('app.integrations.platnik.declarations.import_year', return_value={'mode': 'applied'}) as importer:
            self.assertEqual(process_next()['state'], 'completed')
        importer.assert_called_once_with(2025, company_ids=[self.company])

    def test_full_year_filing_read_uses_twelve_months_and_keeps_source_failures_separate(self):
        enqueue(self.admin,'declaration_year',[self.company],2026)
        with patch('app.integrations.enova.connection_settings.load_connection',return_value=self.config), \
             patch('app.integrations.platnik.declarations.import_months',return_value={'mode':'applied','documents':3}) as monthly, \
             patch('app.integrations.platnik.declarations.import_year',return_value={'mode':'applied','documents':1}) as annual, \
             patch('app.services.declaration_year.read_enova',side_effect=ValueError('Brak odczytu')):
            self.assertEqual(process_next()['state'],'partial')
        monthly.assert_called_once_with([f'2026-{n:02d}' for n in range(1,13)],company_ids=[self.company])
        annual.assert_called_once_with(2026,company_ids=[self.company])
        self.assertEqual([r['ok'] for r in latest(self.admin)['results']],[True,False])

    def test_full_year_platnik_is_one_batch_for_all_companies_even_when_enova_config_is_broken(self):
        enqueue(self.admin,'declaration_year',[self.company,self.other],2026)
        with patch('app.integrations.enova.connection_settings.load_connection',side_effect=ValueError('Błąd konfiguracji')), \
             patch('app.integrations.platnik.declarations.import_months',return_value={'mode':'applied'}) as monthly, \
             patch('app.integrations.platnik.declarations.import_year',return_value={'mode':'applied'}) as annual:
            self.assertEqual(process_next()['state'],'partial')
        monthly.assert_called_once()
        annual.assert_called_once()
        self.assertEqual(monthly.call_args.kwargs['company_ids'],[self.company,self.other])
        self.assertEqual([r['ok'] for r in latest(self.admin)['results']],[True,True,False,False])

    def test_direct_full_year_platnik_starts_without_automatic_worker_flags(self):
        with patch('app.integrations.platnik.declarations.import_months',return_value={'mode':'applied','documents':17}) as monthly, \
             patch('app.integrations.platnik.declarations.import_year',return_value={'mode':'applied','documents':2}) as annual, \
             patch('app.integrations.enova.connection_settings.load_connection',side_effect=AssertionError('unselected source')):
            value = run_now(self.admin,'declaration_year',[self.company,self.other],2026,['platnik'])
        self.assertEqual(value['state'],'completed')
        self.assertEqual(value['execution'],'direct')
        self.assertEqual(monthly.call_args.args[0],[f'2026-{month:02d}' for month in range(1,13)])
        self.assertEqual(monthly.call_args.kwargs['company_ids'],[self.company,self.other])
        annual.assert_called_once_with(2026,company_ids=[self.company,self.other])
        self.assertEqual(value['results'][0]['batch_documents'],17)
        self.assertEqual(latest(self.admin)['state'],'completed')
        self.assertIsNone(get_setting('background_worker'))

    def test_direct_monthly_success_is_visible_when_annual_reports_fail(self):
        with patch('app.integrations.platnik.declarations.import_months',return_value={'mode':'applied','documents':17}), \
             patch('app.integrations.platnik.declarations.import_year',side_effect=ValueError('Brak IWA/ZSWA')):
            value = run_now(self.admin,'declaration_year',[self.company],2026,['platnik'])
        self.assertEqual(value['state'],'partial')
        self.assertTrue(value['results'][0]['monthly_imported'])
        self.assertEqual(value['results'][0]['batch_documents'],17)
        self.assertIn('IWA',value['results'][0]['error'])

    def test_direct_busy_source_returns_a_failure_instead_of_leaving_a_queued_request(self):
        with patch('app.services.checking_refresh._execute',return_value=None):
            value = run_now(self.admin,'declaration_year',[self.company],2026,['platnik'])
        self.assertEqual(value['state'],'failed')
        self.assertIn('zajęte',value['error'])
        self.assertEqual(latest(self.admin)['state'],'failed')
        recover_interrupted()
        self.assertEqual(latest(self.admin)['state'],'failed')

    def test_staff_can_queue_reads_under_current_module_permissions_without_admin_credentials(self):
        employee = self.make_employee()
        request = enqueue(employee,'enova',[self.company],'2026-11')
        self.assertEqual(latest(employee)['id'],request['id'])
        self.assertIsNone(latest(self.admin))
        with patch('app.services.checking_refresh.require_access',side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                enqueue(employee,'ezla',[self.company],'2026-11')

    def test_checking_selection_carries_company_ids_and_completed_request_refreshes_existing_view_once(self):
        from PyQt6.QtCore import QItemSelectionModel
        from app.accounting.accounting_ui import AccountingPage
        from app.integrations.enova.accounting import list_accounting
        page = AccountingPage(self.admin,department='accounting')
        self.addCleanup(page.close)
        page.render(list_accounting(self.admin,'2026-11'),'2026-11')
        table = page.tables['accounting']
        for index in range(table.rowCount()):
            if table.item(index,0).text() in ('A','B'):
                table.selectionModel().select(table.model().index(index,0),
                    QItemSelectionModel.SelectionFlag.Select|QItemSelectionModel.SelectionFlag.Rows)
        self.assertEqual(page.selected_company_ids(),[self.company,self.other])
        controls = page.refresh_controls
        controls.refresh_view = Mock()
        value = enqueue(self.admin,'enova',[self.company],'2026-11')
        controls.loaded(value)
        controls.refresh_view.assert_not_called()
        value = {**value,'state':'completed','finished_at':'2026-11-13T12:00:00'}
        controls.loaded(value)
        controls.loaded(value)
        controls.refresh_view.assert_called_once()
