from unittest import TestCase
from unittest.mock import patch, MagicMock, Mock
from tests.base import DbTestCase
from app.db.dao_conn import get_conn
from app.integrations.saldeo_web.history import parse, ingest, apply_pending, list_history, notification_batches


class WorkerRunTests(TestCase):
    def test_persists_partial_results_before_browser_finishes_without_saving_twice(self):
        from app.integrations.saldeo_web.sync import run

        item = {'text': 'DEMOCO - Komplet dokumentów\nListopad 2026', 'completion_basis': 'verified'}
        lock = MagicMock()
        lock.return_value.__enter__.return_value = True

        def read(_config, _stop, progress, *, items_ready, summary_ready):
            items_ready([item])
            ingest.assert_called_once_with([item], 'https://saldeo.test/history')
            progress('verifying_operations', {'verified': 1})
            return {'state': 'ok', 'items': [item]}

        with patch('app.integrations.saldeo_web.sync.load',
                   return_value={'enabled': True, 'history_url': 'https://saldeo.test/history'}), \
             patch('app.integrations.saldeo_web.sync.browser_lock', lock), \
             patch('app.integrations.saldeo_web.sync.read_history', side_effect=read), \
             patch('app.integrations.saldeo_web.sync.ingest', return_value=1) as ingest, \
             patch('app.integrations.saldeo_web.sync.apply_pending', return_value=1) as apply, \
             patch('app.integrations.saldeo_web.sync.set_setting') as save:
            result = run()

        self.assertEqual((result['new'], result['applied']), (1, 1))
        ingest.assert_called_once()
        apply.assert_called_once()
        self.assertTrue(any('"stage": "verifying_operations"' in call.args[1] and '"applied": 1' in call.args[1]
                            for call in save.call_args_list))

    def test_worker_reports_page_row_and_short_name_match_counts(self):
        from app.integrations.saldeo_web.sync import run
        item = {'title': 'DEMOCO - Komplet dokumentów', 'period': 'Październik 2026',
                'text': 'DEMOCO - Komplet dokumentów\nPaździernik 2026',
                'completion_basis': 'verified'}
        lock = MagicMock()
        lock.return_value.__enter__.return_value = True
        saved = []
        with patch('app.integrations.saldeo_web.sync.load', return_value={'enabled': True, 'history_url': 'https://saldeo.test/history'}), \
             patch('app.integrations.saldeo_web.sync.browser_lock', lock), \
             patch('app.integrations.saldeo_web.sync.apply_pending', return_value=2) as apply, \
             patch('app.integrations.saldeo_web.sync.read_history',
                   side_effect=lambda _config, _stop, progress, **_options: (
                       progress('history_page_read', {'pages': 3, 'rows_seen': 8, 'items': 1}),
                       {'state': 'ok', 'items': [item], 'pages': 3, 'rows_seen': 8,
                        'operations': 1, 'verified': 1, 'unverified': 0})[1]), \
             patch('app.integrations.saldeo_web.sync.ingest', return_value=1), \
             patch('app.integrations.saldeo_web.sync.set_setting', side_effect=lambda key, value: saved.append((key, value))):
            result = run()
        self.assertEqual((result['pages'], result['rows_seen'], result['scanned'], result['recognized'],
                          result['new'], result['applied'], result['verified'], result['unverified']),
                         (3, 8, 1, 1, 1, 2, 1, 0))
        self.assertEqual(apply.call_count, 1)
        self.assertEqual(len(apply.call_args.args[0]), 1)
        verification = apply.call_args.args[0][next(iter(apply.call_args.args[0]))]
        self.assertEqual(verification['basis'], 'verified')
        self.assertTrue(any('"stage": "history_page_read"' in value for _key, value in saved))

    def test_unverified_completion_is_not_ingested_or_applied(self):
        from app.integrations.saldeo_web.sync import run
        item = {'title': 'DEMOCO - Komplet dokumentów', 'period': 'Listopad 2026',
                'text': 'DEMOCO - Komplet dokumentów\nListopad 2026'}
        summary = {'state': 'ok', 'period': '2026-11', 'companies': 1,
                   'accounting': 1, 'payroll': 1, 'documents': 1}
        lock = MagicMock()
        lock.return_value.__enter__.return_value = True
        with patch('app.integrations.saldeo_web.sync.load',
                   return_value={'enabled': True, 'history_url': 'https://saldeo.test/history'}), \
             patch('app.integrations.saldeo_web.sync.browser_lock', lock), \
             patch('app.integrations.saldeo_web.sync.read_history',
                   return_value={'state': 'ok', 'items': [item], 'pages': 1, 'rows_seen': 1,
                                 'operations': 1, 'verified': 0, 'unverified': 1,
                                 'settlement_summary': summary}), \
             patch('app.integrations.saldeo_web.sync.ingest', return_value=0) as ingest, \
             patch('app.integrations.saldeo_web.sync.apply_pending', return_value=0) as apply, \
             patch('app.integrations.saldeo_web.sync.set_setting'):
            result = run()

        ingest.assert_called_once_with([], 'https://saldeo.test/history')
        apply.assert_called_once_with({})
        self.assertEqual((result['recognized'], result['unverified'], result['applied']), (0, 1, 0))
        self.assertEqual(result['settlement_summary'], summary)

    def test_inferred_completion_cannot_update_monthly_status(self):
        from app.integrations.saldeo_web.sync import run
        item = {'title': 'DEMOCO - Komplet dokumentów', 'period': 'Grudzień 2026',
                'text': 'DEMOCO - Komplet dokumentów\nGrudzień 2026\nLokalne wnioskowanie.',
                'completion_basis': 'inferred_previous_month'}
        lock = MagicMock()
        lock.return_value.__enter__.return_value = True
        with patch('app.integrations.saldeo_web.sync.load',
                   return_value={'enabled': True, 'history_url': 'https://saldeo.test/history'}), \
             patch('app.integrations.saldeo_web.sync.browser_lock', lock), \
             patch('app.integrations.saldeo_web.sync.read_history',
                   return_value={'state': 'ok', 'items': [item], 'pages': 1, 'rows_seen': 1,
                                 'operations': 1, 'verified': 0, 'inferred': 1, 'unverified': 0}), \
             patch('app.integrations.saldeo_web.sync.ingest', return_value=0) as ingest, \
             patch('app.integrations.saldeo_web.sync.apply_pending', return_value=0) as apply, \
             patch('app.integrations.saldeo_web.sync.set_setting'):
            result = run()

        self.assertEqual(ingest.call_args.args[0], [])
        apply.assert_called_once_with({})
        self.assertEqual((result['recognized'], result['inferred'], result['unverified']), (0, 0, 1))


class SaldeoStatusDisplayTests(TestCase):
    def test_manual_check_uses_the_server_operation_when_connected(self):
        from app.admin.settings.saldeo_web_settings import SaldeoWebSettings
        from app.integrations.saldeo_web.settings import DEFAULTS

        with patch('app.security.authorization.is_administrator', return_value=True), \
             patch('app.admin.settings.saldeo_web_settings.load', return_value=DEFAULTS):
            panel = SaldeoWebSettings(42)
        self.addCleanup(panel.close)
        connection = Mock(server_features={'saldeo_run_now'})
        with patch('app.remote.state.client', return_value=connection), \
             patch('app.integrations.saldeo_web.sync.run_now', return_value={'state': 'ok'}) as run_now, \
             patch.object(panel.runner, 'submit') as submit:
            panel.check_button.click()
            self.assertFalse(panel.check_button.isEnabled())
            work, done, _ = submit.call_args.args
            done(work())
        run_now.assert_called_once_with(42)
        self.assertTrue(panel.check_button.isEnabled())

    def test_inferred_completion_is_labeled_local_and_not_as_a_saldeo_change(self):
        from app.admin.settings.saldeo_web_settings import event_result_label

        self.assertIn('lokalnie', event_result_label({
            'state': 'applied', 'completion_basis': 'inferred_previous_month'}))
        self.assertIn('Saldeo bez zmian', event_result_label({
            'state': 'applied', 'completion_basis': 'inferred_previous_month'}))

    def test_failure_summary_shows_stage_reason_counts_and_error_type(self):
        from app.admin.settings.saldeo_web_settings import status_summary

        summary = status_summary({
            'state': 'error', 'stage': 'rows_not_found', 'reason': 'rows_not_found',
            'error_type': 'RuntimeError', 'pages': 1, 'rows_seen': 0,
            'operations': 3, 'verified': 1, 'inferred': 1, 'incomplete': 2, 'unverified': 1,
            'unverified_reasons': {'destination_period_mismatch': 1},
            'checked_at': '2026-12-07T15:00:00+01:00',
        }, 'Nie udało się sprawdzić Saldeo.')

        self.assertIn('Błąd odczytu — sprawdź przeglądarkę i selektory', summary)
        self.assertIn('Nie znaleziono wpisów zgodnych z selektorem', summary)
        self.assertIn('Historia pokazała stronę/paginator, ale nie wpisy', summary)
        self.assertIn('strony: 1; wpisy: 0', summary)
        self.assertIn('komplety w historii: 3; potwierdzone kompletne: 1; wnioskowane lokalnie: 1; niekompletne: 2; niepotwierdzone: 1', summary)
        self.assertIn('Błąd: RuntimeError', summary)
        self.assertIn('1 — otwarto inny miesiąc', summary)


class ParserTests(TestCase):
    def test_plain_and_wrapped_company_names_and_invalid_month(self):
        self.assertEqual(parse('MERIT. informuje o dostarczeniu dokumentów za 10/2026'), ('MERIT.', '2026-10'))
        self.assertEqual(parse('Klient (MERIT.) informuje o dostarczeniu kompletu dokumentów za 10/2026'), ('MERIT.', '2026-10'))
        self.assertEqual(parse('Klient (Firma Testowa (MERIT.)) informuje o dostarczeniu kompletu dokumentów za 10/2026'),
                         ('Firma Testowa (MERIT.)', '2026-10'))
        self.assertIsNone(parse('MERIT. informuje o dostarczeniu dokumentów za 13/2026'))

    def test_only_confirmed_completion_items_can_be_applied(self):
        from app.integrations.saldeo_web.history import verified_event_keys
        base = {'company': 'DEMOCO', 'title': 'DEMOCO - Komplet dokumentów',
                'period': 'Listopad 2026', 'text': 'DEMOCO - Komplet dokumentów\nListopad 2026'}

        keys = verified_event_keys([
            {**base, 'completion_basis': 'verified'},
            {**base, 'completion_basis': 'inferred_previous_month'},
            {**base, 'completion_basis': 'legacy'},
        ], 'https://saldeo.test/history')

        self.assertEqual(len(keys), 1)
        verification = next(iter(keys.values()))
        self.assertEqual(verification['basis'], 'verified')
        self.assertEqual(verification['source_period'], 'Listopad 2026')
        self.assertEqual(verified_event_keys([{**base, 'completion_basis': 'inferred_previous_month'}], 'source'), {})


class HistoryTests(DbTestCase):
    def setUp(self):
        super().setUp()
        self.company = self.make_company()
        with get_conn() as conn:
            self.admin = conn.execute('SELECT id FROM pracownicy WHERE is_admin=1').fetchone()[0]
            conn.execute('UPDATE firmy SET nazwa_saldeo_firmy=%s WHERE id=%s', ('MERIT.',self.company))
        self.items = [{'text':'MERIT. informuje o dostarczeniu dokumentów za 10/2026', 'id':'1'}]

    def test_verification_names_exclude_aliases_shared_with_another_company(self):
        from app.integrations.saldeo_web.history import verification_company_names

        with get_conn() as conn:
            conn.execute('UPDATE firmy SET nazwa=%s,nazwa_skrocona=%s WHERE id=%s',
                         ('Firma Testowa sp. z o.o.', 'Firma Testowa', self.company))
        self.assertEqual(verification_company_names()['merit.'],
                         {'merit.', 'firma testowa sp. z o.o.', 'firma testowa'})
        self.make_company('Inna firma', nazwa_skrocona='Firma Testowa')
        self.assertEqual(verification_company_names()['merit.'], {'merit.', 'firma testowa sp. z o.o.'})

    def test_pending_event_with_nested_company_label_resolves_to_existing_mapping(self):
        item = {'text': 'Klient (Inna nazwa (oddział) (MERIT.)) informuje o dostarczeniu kompletu dokumentów za 10/2026'}
        self.assertEqual(ingest([item], 'source'), 1)
        self.assertEqual(apply_pending(), 1)
        self.assertEqual(list_history(self.admin)[0]['firma_id'], self.company)

    def test_restart_replays_without_duplicates_or_changing_delivery_date(self):
        self.assertEqual(ingest(self.items,'https://example.test/history'),1)
        self.assertEqual(apply_pending(),1)
        with get_conn() as conn:
            conn.execute("UPDATE statusy_miesieczne SET data_dostarczenia='2026-10-20' WHERE firma_id=%s",(self.company,))
        self.assertEqual(ingest(self.items,'https://example.test/history'),0)
        self.assertEqual(apply_pending(),0)
        with get_conn() as conn:
            self.assertEqual(conn.execute('SELECT data_dostarczenia FROM statusy_miesieczne WHERE firma_id=%s',(self.company,)).fetchone()[0],'2026-10-20')
        self.assertEqual(len(list_history(self.admin)),1)

    def test_unmapped_backlog_does_not_block_new_deliveries(self):
        source = 'https://example.test/history'
        unknown = [{'text': f'Firma {i} informuje o dostarczeniu dokumentów za 10/2026'}
                   for i in range(500)]
        self.assertEqual(ingest(unknown, source), 500)
        self.assertEqual(apply_pending(), 0)
        self.assertEqual(ingest(self.items, source), 1)
        self.assertEqual(apply_pending(), 1)
        self.assertEqual(len(notification_batches(self.admin)),1)

    def test_unknown_and_ambiguous_names_wait_for_mapping(self):
        with get_conn() as conn:
            conn.execute('UPDATE firmy SET nazwa_saldeo_firmy=NULL WHERE id=%s',(self.company,))
        item = {'text': 'Nazwa z Saldeo (MERIT.) informuje o dostarczeniu dokumentów za 10/2026'}
        ingest([item], 'source')
        self.assertEqual(apply_pending(),0)
        self.assertEqual(list_history(self.admin)[0]['state'],'needs_mapping')
        with get_conn() as conn:
            conn.execute('UPDATE firmy SET nazwa_saldeo_firmy=%s WHERE id=%s',('MERIT.',self.company))
        second = self.make_company(nazwa='Duplicate')
        with get_conn() as conn:
            conn.execute('UPDATE firmy SET nazwa_saldeo_firmy=%s WHERE id=%s',(' merit. ',second))
        self.assertEqual(apply_pending(),0)
        with get_conn() as conn:
            conn.execute('UPDATE firmy SET nazwa_saldeo_firmy=NULL WHERE id=%s',(second,))
        self.assertEqual(apply_pending(),1)

    def test_failed_apply_keeps_inbox_pending_for_retry(self):
        ingest(self.items,'source')
        with patch('app.integrations.saldeo_web.history.datetime') as clock:
            clock.now.side_effect = RuntimeError('failure before update')
            with self.assertRaises(RuntimeError):
                apply_pending()
        self.assertEqual(list_history(self.admin)[0]['state'],'pending')
        self.assertEqual(apply_pending(),1)

    def test_batches_group_multiple_companies_and_inactive_user_has_no_history(self):
        second = self.make_company(nazwa='Second')
        with get_conn() as conn:
            conn.execute('UPDATE firmy SET nazwa_saldeo_firmy=%s WHERE id=%s',('ALFA',second))
        ingest(self.items + [{'text':'ALFA informuje o dostarczeniu dokumentów za 10/2026'}],'source')
        self.assertEqual(apply_pending(),2)
        self.assertEqual(len(notification_batches(self.admin)),1)
        self.assertIn('2 zgłoszeń',notification_batches(self.admin)[0]['title'])
        self.assertEqual(list_history(None),[])


class SaldeoPopupFormatTests(TestCase):
    def test_complete_card_with_polish_month_is_distinct_from_operation_status(self):
        self.assertEqual(parse('done\nBWSERVIC - Komplet dokumentów\nPaździernik 2026\n09:13'),('BWSERVIC','2026-10'))
        self.assertIsNone(parse('BWSERVIC\nZakończone\nPaździernik 2026'))
        self.assertIsNone(parse('BWSERVIC - Komplet dokumentów\nNieznany 2026'))
        self.assertEqual(parse('ABC - XYZ - Komplet dokumentów\nGrudzień 2026'),('ABC - XYZ','2026-12'))

    def test_history_displays_the_saved_notification_period_without_claiming_verification(self):
        from app.admin.settings.saldeo_web_settings import SaldeoHistory

        body = 'done\nSKOBALSK - Komplet dokumentów\nListopad 2026\n22:49'
        row = {'body': body, 'miesiac': '2026-11', 'company_name': 'SKOBALSK', 'detected_at': '2026-12-08',
               'source_time': None, 'source_period': None, 'completion_basis': 'legacy', 'state': 'applied'}
        view = SaldeoHistory(1)
        self.addCleanup(view.close)
        view.render(([row, {**row, 'source_period': 'Grudzień 2026', 'completion_basis': 'inferred_previous_month'},
                      {**row, 'body': 'done'}], {}))
        self.assertEqual(view.table.item(0, 4).text(), '2026-11')
        self.assertIn('z zapisanego powiadomienia', view.table.item(0, 4).toolTip())
        self.assertEqual(view.table.item(1, 4).text(), 'Grudzień 2026')
        self.assertEqual(view.table.item(2, 4).text(), '—')


class SaldeoPopupReplayTests(DbTestCase):
    def test_pending_inference_can_only_be_applied_after_direct_confirmation(self):
        from app.db.dao_monthly import get_month_status
        from app.integrations.saldeo_web.history import verified_event_keys

        company = self.make_company('SKOBALSK', nazwa_saldeo_firmy='SKOBALSK')
        item = {'text': 'SKOBALSK - Komplet dokumentów\nListopad 2026', 'period': 'Listopad 2026'}
        ingest([{**item, 'completion_basis': 'inferred_previous_month', 'source_period': 'Grudzień 2026'}], 'source')
        self.assertEqual(apply_pending(), 0)
        self.assertIsNone(get_month_status(company, '2026-11'))

        evidence = verified_event_keys([{**item, 'completion_basis': 'verified'}], 'source')
        self.assertEqual(apply_pending(evidence), 1)
        self.assertEqual(get_month_status(company, '2026-11')['dokumenty_dostarczone'], 1)

    def test_newer_source_time_refreshes_history_without_reapplying_the_month(self):
        from app.integrations.saldeo_web.history import verified_event_keys

        self.make_company('SKOBALSK', nazwa_saldeo_firmy='SKOBALSK')
        legacy = {'text': 'SKOBALSK - Komplet dokumentów\nListopad 2026'}
        self.assertEqual(ingest([legacy], 'source'), 1)
        self.assertEqual(apply_pending(), 1)
        with get_conn() as conn:
            conn.execute("UPDATE saldeo_web_events SET detected_at='2024-12-08 10:00:00+01'")
        before, = list_history(1)
        verified = {**legacy, 'completion_basis': 'verified', 'source_period': 'Listopad 2026'}
        for time in ('11-12-2026, 14:55', '09-12-2026, 08:15'):
            item = {**verified, 'time': time}
            self.assertEqual(ingest([item], 'source'), 0)
            self.assertEqual(apply_pending(verified_event_keys([item], 'source')), 0)
        after, = list_history(1)
        self.assertEqual(after['source_time'], '11-12-2026, 14:55')
        self.assertGreater(after['detected_at'], before['detected_at'])
        self.assertEqual((after['applied_at'], after['attempts']), (before['applied_at'], before['attempts']))

    def test_position_and_clock_changes_do_not_repeat_completion(self):
        first = {'id':'','title':'BWSERVIC - Komplet dokumentów','period':'Październik 2026',
                 'text':'done\nBWSERVIC - Komplet dokumentów\nPaździernik 2026\n09:13'}
        second = {**first,'text':first['text'].replace('09:13','Wczoraj')}
        self.assertEqual(ingest([first],'source'),1)
        self.assertEqual(ingest([second],'source'),0)

    def test_rechecking_verified_month_enriches_existing_history_without_reapplying_it(self):
        from app.integrations.saldeo_web.history import verified_event_keys

        self.make_company('SKOBALSK', nazwa_saldeo_firmy='SKOBALSK')
        item = {'text': 'done\nSKOBALSK - Komplet dokumentów\nListopad 2026\n22:49'}
        self.assertEqual(ingest([item], 'source'), 1)
        self.assertEqual(apply_pending(), 1)
        before, = list_history(1)
        self.assertIsNone(before['source_period'])

        verified = {**item, 'source_period': 'Listopad 2026', 'completion_basis': 'verified'}
        self.assertEqual(ingest([verified], 'source'), 0)
        self.assertEqual(apply_pending(verified_event_keys([verified], 'source')), 0)
        after, = list_history(1)
        self.assertEqual((after['source_period'], after['completion_basis']), ('Listopad 2026', 'verified'))
        self.assertEqual((after['applied_at'], after['attempts']), (before['applied_at'], before['attempts']))
