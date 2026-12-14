import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch, Mock, MagicMock
from app.integrations.saldeo_web.executable import resolve
from app.integrations.saldeo_web.browser import remember_login_fields
from app.integrations.saldeo_web.settings import DEFAULTS


class BrowserSetupTests(TestCase):
    def test_per_user_chrome_is_found_without_playwright_channel_detection(self):
        with TemporaryDirectory() as directory, patch.dict(os.environ,{'LOCALAPPDATA':directory}), \
             patch('app.integrations.saldeo_web.executable.registry_candidates',return_value=[]):
            path = Path(directory)/'Google/Chrome/Application/chrome.exe'
            path.parent.mkdir(parents=True)
            path.touch()
            self.assertEqual(resolve({'channel':'chrome'}),str(path))

    def test_explicit_browser_path_and_registry_path_are_supported(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)/'chrome.exe'
            path.touch()
            self.assertEqual(resolve({'channel':'msedge','executable_path':str(path)}),str(path))
            with patch('app.integrations.saldeo_web.executable.registry_candidates',return_value=[path]):
                self.assertEqual(resolve({'channel':'chrome'}),str(path))
        with self.assertRaisesRegex(ValueError,'Wskazany plik'):
            resolve({'executable_path':'not-a-browser.exe'})

    def test_only_unique_controls_are_learned_and_existing_fields_are_preserved(self):
        page = Mock()
        page.locator.return_value.count.return_value = 1
        config = {**DEFAULTS,'username_selector':'#existing','submit_selector':''}
        with patch('app.security.authorization.is_administrator',return_value=True), \
             patch('app.integrations.saldeo_web.settings.load',return_value=config), \
             patch('app.db.dao_app_settings.set_setting') as save:
            self.assertTrue(remember_login_fields(page,1))
            import json
            value = json.loads(save.call_args.args[1])
            self.assertEqual(value['username_selector'],'#existing')
            self.assertEqual(value['password_selector'],'input[qa-id="password"]')
            self.assertEqual(value['submit_selector'],'button[qa-id="login-button"]')
            self.assertFalse(value['enabled'])
            self.assertNotIn('input_value',repr(page.mock_calls))
        page.locator.return_value.count.return_value = 2
        with patch('app.db.dao_app_settings.set_setting') as save:
            self.assertFalse(remember_login_fields(page,1))
            save.assert_not_called()


class HistoryReadTests(TestCase):
    def run_history(self, *, empty_marker=False, operations=(), settings=None, summary_ready=None, items_ready=None):
        from types import SimpleNamespace
        from app.integrations.saldeo_web.browser import read_history
        from app.integrations.saldeo_web.settings import DEFAULTS

        page = Mock()
        row_locator = Mock()
        row_locator.filter.return_value = row_locator
        row_locator.count.return_value = len(operations)
        row_locator.evaluate_all.return_value = operations
        empty_locator = Mock()
        empty_locator.filter.return_value = empty_locator
        empty_locator.count.return_value = int(empty_marker)
        marker = Mock()
        paginator = Mock()
        paginator.first = paginator
        paginator.count.return_value = 1
        paginator.nth.return_value = paginator
        paginator.input_value.return_value = '1'
        paginator.evaluate.return_value = 'input'
        paginator.get_attribute.return_value = '1'
        paginator.is_visible.return_value = True
        page.locator.side_effect = lambda selector: {
            DEFAULTS['logged_in_selector']: marker,
            DEFAULTS['item_selector']: row_locator,
            'input[qa-id="paginatorPage"]': paginator,
            '#empty': empty_locator,
        }[selector]
        context = Mock()
        context.pages = [page]
        playwright = MagicMock()
        playwright.return_value.__enter__.return_value.chromium.launch_persistent_context.return_value = context
        config = {**DEFAULTS, 'enabled': True, 'empty_selector': '#empty' if empty_marker else '', **(settings or {})}
        updates = []
        with patch.dict('sys.modules', {
            'playwright.sync_api': SimpleNamespace(sync_playwright=playwright, Error=RuntimeError),
        }), patch('app.integrations.saldeo_web.browser.open_authenticated_history', return_value=True), \
             patch('app.integrations.saldeo_web.settings.validate'), \
             patch('app.integrations.saldeo_web.browser.profile_path', return_value='profile'), \
             patch('app.integrations.saldeo_web.browser.resolve_browser', return_value='browser.exe'):
            result = read_history(config, progress=lambda stage, counts: updates.append((stage, counts)),
                                  summary_ready=summary_ready, items_ready=items_ready)
        return result, updates, context

    def test_saves_first_confirmation_before_verifying_the_next_company(self):
        first = {'company': 'ALFA', 'period': 'Listopad 2026', 'action_count': 1}
        second = {**first, 'company': 'BETA'}
        confirmed = {**first, 'completion_basis': 'verified'}
        persist = Mock()

        def verify(_page, _config, operation):
            if operation['company'] == 'BETA':
                persist.assert_called_once_with([confirmed])
                return [], 'destination_timeout', False
            return [confirmed], None, True

        with patch('app.integrations.saldeo_web.browser._verify_operation', side_effect=verify):
            result, _updates, _context = self.run_history(operations=[first, second], items_ready=persist)
        self.assertEqual((result['state'], result['items']), ('partial', [confirmed]))
        persist.assert_called_once_with([confirmed])

    def test_unmatched_row_selector_is_reported_as_partial_not_empty_success(self):
        result, updates, context = self.run_history()
        self.assertEqual((result['state'], result['reason'], result['rows_seen']), ('partial', 'rows_not_found', 0))
        self.assertEqual(updates[-1][0], 'rows_not_found')
        context.close.assert_called_once()

    def test_configured_empty_history_marker_allows_confirmed_empty_result(self):
        result, _updates, _context = self.run_history(empty_marker=True)
        self.assertEqual((result['state'], result['pages'], result['rows_seen']), ('ok', 1, 0))

    def test_confirmed_summary_is_delivered_before_an_incomplete_history_scan(self):
        snapshot = {'state': 'ok', 'period': '2026-11', 'rows': [{'company_name': 'Firma (DEMO.)'}]}
        summary = {'state': 'ok', 'period': '2026-11', 'new_accounting': 1}
        ready = Mock(return_value=summary)
        with patch('app.integrations.saldeo_web.settlement_summary.read_summary', return_value=snapshot):
            result, updates, _ = self.run_history(settings={'summary_enabled': True}, summary_ready=ready)
        ready.assert_called_once_with(snapshot)
        self.assertEqual(result['reason'], 'rows_not_found')
        self.assertEqual(result['settlement_summary'], summary)
        self.assertEqual(updates[-2][0], 'settlement_summary_read')
        self.assertEqual(updates[-2][1]['settlement_summary'], summary)

    def test_publishes_separate_counts_for_unverified_operations(self):
        operations = [
            {'company': 'FIRST', 'period': ''},
            {'company': 'SECOND', 'period': 'Listopad 2026', 'action_count': 0},
            {'company': 'THIRD', 'period': 'Listopad 2026', 'action_count': 1},
        ]
        with patch('app.integrations.saldeo_web.browser._verify_operation',
                   return_value=([], 'destination_company_mismatch', True)):
            result, updates, _ = self.run_history(operations=operations)
        self.assertEqual(result['unverified'], 3)
        self.assertEqual(result['unverified_reasons'], {
            'operation_context_missing': 1, 'action_ambiguous': 1, 'destination_company_mismatch': 1,
        })
        self.assertEqual(updates[-1][1]['unverified_reasons'], result['unverified_reasons'])

    def test_bad_history_entry_does_not_hide_a_verifiable_duplicate(self):
        operation = {'company': 'ALFA', 'period': 'Listopad 2026', 'action_count': 1}
        confirmed = {**operation, 'completion_basis': 'verified'}
        with patch('app.integrations.saldeo_web.browser._verify_operation',
                   side_effect=[([], 'destination_timeout', True), ([confirmed], None, True)]) as verify:
            result, _updates, _context = self.run_history(
                operations=[{**operation, 'action_count': 0}, operation, operation, operation],
            )
        self.assertEqual(result['items'], [confirmed])
        self.assertEqual(result['unverified'], 0)
        self.assertEqual(verify.call_count, 2)

    def test_partial_verification_publishes_current_month_and_retries_previous_month(self):
        operation = {'company': 'ALFA', 'period': 'Grudzień 2026', 'action_count': 1}
        current = {**operation, 'completion_basis': 'verified'}
        previous = {**current, 'period': 'Listopad 2026'}
        with patch('app.integrations.saldeo_web.browser._verify_operation',
                   side_effect=[([current], 'previous_period_unverified', True), ([current, previous], None, True)]):
            result, _updates, _context = self.run_history(operations=[operation, operation])
        self.assertEqual(result['items'], [current, previous])
        self.assertEqual(result['unverified'], 0)

    def test_uses_registered_short_name_for_combined_notification_label(self):
        operation = {'company': 'Nowa nazwa (oddział) (DEMOCO.)', 'period': 'Listopad 2026', 'action_count': 1}
        settings = {'verification_company_names': {'democo.': {'democo.', 'przykładowa firma'}}}
        with patch('app.integrations.saldeo_web.browser._verify_operation',
                   return_value=([], 'completion_unchecked', True)) as verify:
            result, _updates, _context = self.run_history(
                operations=[operation, {**operation, 'company': 'Democo.'}], settings=settings,
            )
        verify.assert_called_once()
        self.assertEqual(verify.call_args.args[2]['company'], 'DEMOCO.')
        self.assertEqual((result['operations'], result['incomplete']), (2, 1))

    def test_history_reads_beyond_the_old_twenty_page_default_until_last_page(self):
        from types import SimpleNamespace
        from app.integrations.saldeo_web.browser import read_history

        page = Mock()
        row_locator = Mock()
        row_locator.filter.return_value = row_locator
        row_locator.count.return_value = 0
        row_locator.evaluate_all.return_value = []
        empty_locator = Mock()
        empty_locator.filter.return_value = empty_locator
        empty_locator.count.return_value = 1
        marker = Mock()
        paginator = Mock()
        paginator.count.return_value = 1
        paginator.nth.return_value = paginator
        paginator.first = paginator
        paginator.input_value.side_effect = [str(number) for number in range(1, 26)]
        page.locator.side_effect = lambda selector: {
            DEFAULTS['logged_in_selector']: marker,
            DEFAULTS['item_selector']: row_locator,
            'input[qa-id="paginatorPage"]': paginator,
            '#empty': empty_locator,
        }[selector]
        context = Mock()
        context.pages = [page]
        playwright = MagicMock()
        playwright.return_value.__enter__.return_value.chromium.launch_persistent_context.return_value = context
        config = {**DEFAULTS, 'enabled': True, 'empty_selector': '#empty'}
        next_pages = [True] * 24 + [False]
        with patch.dict('sys.modules', {
            'playwright.sync_api': SimpleNamespace(sync_playwright=playwright),
        }), patch('app.integrations.saldeo_web.browser.open_authenticated_history', return_value=True), \
             patch('app.integrations.saldeo_web.browser._next_page', side_effect=next_pages) as advance, \
             patch('app.integrations.saldeo_web.settings.validate'), \
             patch('app.integrations.saldeo_web.browser.profile_path', return_value='profile'), \
             patch('app.integrations.saldeo_web.browser.resolve_browser', return_value='browser.exe'):
            result = read_history(config)

        self.assertEqual((result['state'], result['pages']), ('ok', 25))
        self.assertEqual(advance.call_count, 25)
        context.close.assert_called_once()

    def test_missing_paginator_is_not_treated_as_a_complete_history(self):
        from app.integrations.saldeo_web.browser import _next_page
        page = Mock()
        page.locator.return_value.first.count.return_value = 0
        self.assertIsNone(_next_page(page, {'next_selector': '#next', 'item_selector': '.row'}))

    def test_failed_page_change_is_not_mistaken_for_the_last_page(self):
        from app.integrations.saldeo_web.browser import _next_page
        page = Mock()
        control = Mock()
        control.first = control
        control.count.return_value = 1
        control.is_visible.return_value = True
        control.evaluate.return_value = 'input'
        control.get_attribute.return_value = '5'
        control.input_value.return_value = '1'
        rows = Mock()
        rows.all_inner_texts.return_value = ['same row']
        paginator = Mock()
        paginator.count.return_value = 0
        page.locator.side_effect = lambda selector: {
            '#page': control, '.row': rows, 'input[qa-id="paginatorPage"]': paginator,
        }[selector]
        config = {'next_selector': '#page', 'item_selector': '.row'}
        self.assertTrue(_next_page(page, config, advance=False))
        control.press.assert_not_called()
        page.wait_for_function.assert_not_called()
        page.wait_for_function.side_effect = TimeoutError('page did not change')
        with self.assertRaisesRegex(TimeoutError, 'page did not change'):
            _next_page(page, config)

    def test_page_limit_does_not_open_another_page_or_pause(self):
        from app.integrations.saldeo_web.settings import DEFAULTS

        with patch('app.integrations.saldeo_web.settings.DEFAULTS', {**DEFAULTS, 'max_pages': 1}), \
                patch('app.integrations.saldeo_web.browser._next_page', return_value=True) as paginator:
            result, updates, context = self.run_history(empty_marker=True)
        self.assertEqual((result['state'], result['reason'], result['pages']), ('partial', 'page_limit', 1))
        self.assertEqual(updates[-1][0], 'page_limit')
        self.assertEqual(paginator.call_args.kwargs, {'advance': False})
        context.pages[0].wait_for_timeout.assert_not_called()

    def test_paginator_page_number_is_used_as_the_loop_marker(self):
        from app.integrations.saldeo_web.browser import _history_page_marker
        page = Mock(url='https://saldeo.brainshare.pl/history')
        paginator = Mock()
        paginator.count.return_value = 1
        paginator.nth.return_value = paginator
        paginator.first = paginator
        paginator.input_value.side_effect = ['1', '2', '2']
        page.locator.return_value = paginator

        first = _history_page_marker(page, {'item_selector': '.row'})
        second = _history_page_marker(page, {'item_selector': '.row'})
        repeated = _history_page_marker(page, {'item_selector': '.row'})

        self.assertNotEqual(first, second)
        self.assertEqual(second, repeated)

    def test_two_visible_paginator_controls_must_agree(self):
        from app.integrations.saldeo_web.browser import _history_page_marker
        page = Mock(url='https://saldeo.brainshare.pl/history')
        paginators = Mock()
        top, bottom = Mock(), Mock()
        paginators.count.return_value = 2
        paginators.nth.side_effect = [top, bottom]
        top.input_value.return_value = bottom.input_value.return_value = '1'
        page.locator.return_value = paginators

        marker = _history_page_marker(page, {'item_selector': '.row'})

        self.assertEqual(marker, ('page', ('1', '1')))
        top.input_value.return_value = '2'
        paginators.nth.side_effect = [top, bottom]
        self.assertEqual(_history_page_marker(page, {'item_selector': '.row'}),
                         ('page_ambiguous', ('2', '1')))


class CompletionVerificationTests(TestCase):
    def config(self):
        return {**DEFAULTS, 'login_url': 'https://saldeo.brainshare.pl/login/login.hta'}

    @staticmethod
    def locator(*, count=1, value='', text=''):
        locator = Mock()
        locator.count.return_value = count
        locator.first = locator
        locator.filter.return_value = locator
        locator.input_value.return_value = value
        locator.inner_text.return_value = text
        locator.evaluate.return_value = text
        return locator

    def document_page(self, *, company='DEMOCO', period='Październik 2026',
                      marker_count=1, icon='check_circle_outline', url=None):
        from app.integrations.saldeo_web.browser import DOCUMENT_LIST_PATH
        from app.integrations.saldeo_web.settings import SALDEO_ORIGIN

        page = Mock(url=url or SALDEO_ORIGIN + DOCUMENT_LIST_PATH + '?clientId=42&year=2026&month=10')
        company_field = self.locator(value=company)
        period_button = self.locator(text=period)
        document_rows = self.locator()
        marker = self.locator(count=marker_count)
        icon_locator = self.locator(text=icon)
        marker.locator.return_value = icon_locator
        page.locator.side_effect = {
            'input[qa-id="clientId-input-selected"]': company_field,
            'button[qa-id="open-period-drop-down"]': period_button,
            'bs-mat-table .mat-row': document_rows,
            '[qa-id="document-completed-info-id"]': marker,
        }.__getitem__
        return page

    def test_only_matching_company_month_and_completion_icon_confirm_a_set(self):
        from app.integrations.saldeo_web.browser import _inspect_document_list
        operation = {'company': 'DEMOCO', 'period': 'Październik 2026'}

        self.assertEqual(_inspect_document_list(self.document_page(), self.config(), operation),
                         ('complete', None))
        self.assertEqual(_inspect_document_list(
            self.document_page(company='OTHER'), self.config(), operation)[0], 'unverified')
        self.assertEqual(_inspect_document_list(
            self.document_page(period='Wrzesień 2026'), self.config(), operation)[0], 'unverified')
        self.assertEqual(_inspect_document_list(
            self.document_page(icon='radio_button_unchecked'), self.config(), operation)[0], 'unchecked')

    def test_full_company_name_passes_only_with_the_matching_registered_alias(self):
        from app.integrations.saldeo_web.browser import _inspect_document_list

        operation = {'company': 'DEMOCO', 'period': 'Październik 2026'}
        page = self.document_page(company='Demonstracyjna Firma sp. z o.o.')
        self.assertEqual(_inspect_document_list(page, self.config(), operation),
                         ('unverified', 'destination_company_mismatch'))
        config = {**self.config(), 'verification_company_names': {
            'democo': {'democo', 'demonstracyjna firma sp. z o.o.'},
        }}
        self.assertEqual(_inspect_document_list(page, config, operation), ('complete', None))
        self.assertEqual(_inspect_document_list(page, config, {**operation, 'period': 'Listopad 2026'}),
                         ('unverified', 'destination_period_mismatch'))

    def test_checked_document_view_uses_abbreviation_without_requiring_the_full_name(self):
        from app.integrations.saldeo_web.browser import _inspect_document_list

        operation = {'company': 'DEMOCO.', 'period': 'Październik 2026'}
        config = {**self.config(), 'verification_company_names': {'democo.': {'democo.', 'przykładowa firma'}}}
        matched = self.document_page(company='Nowa nazwa (oddział) (DEMOCO.)')
        self.assertEqual(_inspect_document_list(matched, config, operation), ('complete', None))
        for label in ('Inna firma (OTHER.)', 'Przykładowa Firma (DEMOCO)'):
            with self.subTest(label=label):
                self.assertEqual(_inspect_document_list(self.document_page(company=label), config, operation),
                                 ('unverified', 'destination_company_mismatch'))

    def test_missing_ambiguous_or_wrong_origin_markers_are_unverified(self):
        from app.integrations.saldeo_web.browser import _inspect_document_list, DOCUMENT_LIST_PATH
        from app.integrations.saldeo_web.settings import SALDEO_ORIGIN
        operation = {'company': 'DEMOCO', 'period': 'Październik 2026'}

        missing = self.document_page(marker_count=0)
        self.assertEqual(_inspect_document_list(missing, self.config(), operation),
                         ('unchecked', None))
        ambiguous = self.document_page(marker_count=2)
        self.assertEqual(_inspect_document_list(ambiguous, self.config(), operation),
                         ('unverified', 'completion_marker_ambiguous'))
        no_rows = self.document_page()
        no_rows.locator('bs-mat-table .mat-row').count.return_value = 0
        self.assertEqual(_inspect_document_list(no_rows, self.config(), operation),
                         ('unverified', 'destination_context_ambiguous'))
        foreign = self.document_page(
            url='https://different.example' + DOCUMENT_LIST_PATH + '?clientId=42&year=2026&month=10')
        self.assertEqual(_inspect_document_list(foreign, self.config(), operation),
                         ('unverified', 'destination_mismatch'))
        self.assertEqual(SALDEO_ORIGIN, 'https://saldeo.brainshare.pl')

    def test_destination_timeout_is_unverified(self):
        import sys
        from types import SimpleNamespace
        from app.integrations.saldeo_web.browser import _inspect_document_list

        timeout = type('TimeoutError', (Exception,), {})
        page = self.document_page()
        page.locator('input[qa-id="clientId-input-selected"]').wait_for.side_effect = timeout()
        with patch.dict(sys.modules, {'playwright.sync_api': SimpleNamespace(TimeoutError=timeout)}):
            result = _inspect_document_list(
                page, self.config(), {'company': 'DEMOCO', 'period': 'Październik 2026'})
        self.assertEqual(result, ('unverified', 'destination_timeout'))

    def test_verification_clicks_only_the_row_scoped_unique_action_and_returns_to_history(self):
        from datetime import date
        from app.integrations.saldeo_web.browser import _verify_operation, DOCUMENT_LIST_PATH
        from app.integrations.saldeo_web.settings import OPERATIONS_ROWS, SALDEO_ORIGIN, SESSION_SELECTOR

        history_url = SALDEO_ORIGIN + '/biuro/operacje/lista-operacji.hta'
        page = Mock(url=history_url)
        rows = Mock()
        rows.filter.return_value = rows
        row = Mock()
        rows.nth.return_value = row
        buttons = Mock()
        buttons.count.return_value = 1
        action = Mock()
        action.inner_text.return_value = 'Przejdź'
        buttons.nth.return_value = action
        row.locator.return_value = buttons
        paginator = self.locator(count=0)
        logged_in = self.locator()
        document = self.document_page()

        def locate(selector):
            if selector == OPERATIONS_ROWS:
                return rows
            if selector == 'input[qa-id="paginatorPage"]':
                return paginator
            if selector == SESSION_SELECTOR:
                return logged_in
            if selector == 'input[qa-id="clientId-input-selected"]':
                return document.locator(selector)
            if selector == 'button[qa-id="open-period-drop-down"]':
                return document.locator(selector)
            if selector == '[qa-id="document-completed-info-id"]':
                return document.locator(selector)
            return self.locator()

        page.locator.side_effect = locate
        action.click.side_effect = lambda: setattr(
            page, 'url', SALDEO_ORIGIN + DOCUMENT_LIST_PATH + '?clientId=42&year=2026&month=10')
        def wait_for_url(predicate, timeout):
            if not predicate(page.url):
                raise TimeoutError('wrong destination')
        page.wait_for_url.side_effect = wait_for_url
        page.go_back.side_effect = lambda **_kwargs: setattr(page, 'url', history_url)

        result = _verify_operation(page, self.config(), {
            'row_index': 0, 'company': 'DEMOCO', 'period': 'Październik 2026',
        }, today=date(2026, 12, 8))

        self.assertEqual([(item['period'], item['completion_basis']) for item in result[0]],
                         [('Październik 2026', 'verified')])
        self.assertEqual(result[1:], (None, True))
        row.locator.assert_called_once_with(':scope > bs-mat-cell.col-order-7 button')
        action.click.assert_called_once()

    def test_current_month_tick_with_previous_month_unticked_applies_only_to_current_month(self):
        from datetime import date
        from app.integrations.saldeo_web.browser import _verify_operation, DOCUMENT_LIST_PATH
        from app.integrations.saldeo_web.settings import OPERATIONS_ROWS, SALDEO_ORIGIN, SESSION_SELECTOR

        history_url = SALDEO_ORIGIN + '/biuro/operacje/lista-operacji.hta'
        current_url = SALDEO_ORIGIN + DOCUMENT_LIST_PATH + '?clientId=42&year=2027&month=1'
        page = Mock(url=history_url)
        rows = Mock()
        rows.filter.return_value = rows
        row = Mock()
        rows.nth.return_value = row
        buttons = Mock()
        buttons.count.return_value = 1
        action = Mock()
        action.inner_text.return_value = 'Przejdź'
        buttons.nth.return_value = action
        row.locator.return_value = buttons
        paginator = self.locator(count=0)
        logged_in = self.locator()
        page.locator.side_effect = lambda selector: (
            rows if selector == OPERATIONS_ROWS else
            paginator if selector == 'input[qa-id="paginatorPage"]' else
            logged_in if selector == SESSION_SELECTOR else self.locator())
        visited = []
        def goto(url, **_kwargs):
            visited.append(url)
            page.url = url
        def wait_for_url(predicate, **_kwargs):
            if not predicate(page.url):
                raise AssertionError('unexpected destination')
        page.goto.side_effect = goto
        action.click.side_effect = lambda: setattr(page, 'url', current_url)
        page.wait_for_url.side_effect = wait_for_url
        page.go_back.side_effect = lambda **_kwargs: setattr(page, 'url', history_url)
        operation = {'row_index': 0, 'company': 'DEMOCO', 'period': 'styczeń 2027', 'time': ''}

        with patch('app.integrations.saldeo_web.browser._inspect_document_list',
                   side_effect=[('complete', None), ('unchecked', None), ('complete', None)]):
            completions, reason, restored = _verify_operation(
                page, self.config(), operation, today=date(2027, 1, 4))

        self.assertEqual([(item['period'], item['completion_basis'], item['source_period'])
                          for item in completions],
                         [('styczeń 2027', 'verified', 'styczeń 2027')])
        self.assertIsNone(reason)
        self.assertTrue(restored)
        self.assertEqual(visited, [
            SALDEO_ORIGIN + DOCUMENT_LIST_PATH + '?clientId=42&year=2026&month=12',
            current_url,
        ])
        action.click.assert_called_once()

    def test_ambiguous_row_actions_are_never_clicked(self):
        from app.integrations.saldeo_web.browser import _verify_operation
        from app.integrations.saldeo_web.settings import OPERATIONS_ROWS, SALDEO_ORIGIN

        page = Mock(url=SALDEO_ORIGIN + '/biuro/operacje/lista-operacji.hta')
        rows = Mock()
        rows.filter.return_value = rows
        row = Mock()
        rows.nth.return_value = row
        buttons = Mock()
        buttons.count.return_value = 2
        first, second = Mock(), Mock()
        first.inner_text.return_value = second.inner_text.return_value = 'Przejdź'
        buttons.nth.side_effect = [first, second]
        row.locator.return_value = buttons
        page.locator.side_effect = lambda selector: (
            rows if selector == OPERATIONS_ROWS else self.locator(count=0))

        result = _verify_operation(page, self.config(), {
            'row_index': 0, 'company': 'DEMOCO', 'period': 'Październik 2026',
        })

        self.assertEqual(result, ([], 'action_ambiguous', True))
        first.click.assert_not_called()
        second.click.assert_not_called()

    def test_current_and_previous_month_rules_include_year_boundary(self):
        from datetime import date
        from app.integrations.saldeo_web.browser import (
            _calendar_month_pair, _completion_outputs)

        current, previous = _calendar_month_pair(date(2027, 1, 4))
        self.assertEqual((current, previous), ('styczeń 2027', 'grudzień 2026'))
        operation = {'company': 'DEMOCO', 'period': current, 'time': ''}

        current_only = _completion_outputs(operation, 'complete', 'unchecked', date(2027, 1, 4))
        self.assertEqual([(item['period'], item['completion_basis']) for item in current_only],
                         [('styczeń 2027', 'verified')])
        self.assertEqual(current_only[0]['source_period'], 'styczeń 2027')
        both_checked = _completion_outputs(operation, 'complete', 'complete', date(2027, 1, 4))
        self.assertEqual({(item['period'], item['completion_basis']) for item in both_checked},
                         {('styczeń 2027', 'verified'), ('grudzień 2026', 'verified')})
        previous_only = _completion_outputs(operation, 'unchecked', 'complete', date(2027, 1, 4))
        self.assertEqual([(item['period'], item['completion_basis']) for item in previous_only],
                         [('grudzień 2026', 'verified')])

    def test_old_or_future_periods_are_never_remapped(self):
        from datetime import date
        from app.integrations.saldeo_web.browser import _completion_outputs
        operation = {'company': 'DEMOCO', 'period': 'marzec 2025', 'time': ''}

        results = _completion_outputs(operation, 'complete', 'unchecked', date(2026, 12, 8))

        self.assertEqual([(item['period'], item['completion_basis']) for item in results],
                         [('marzec 2025', 'verified')])
        future = _completion_outputs(
            {'company': 'DEMOCO', 'period': 'styczeń 2028', 'time': ''},
            'complete', 'unchecked', date(2026, 12, 8))
        self.assertEqual([(item['period'], item['completion_basis']) for item in future],
                         [('styczeń 2028', 'verified')])

    def test_previous_month_lookup_changes_only_read_navigation_period_and_restores(self):
        from app.integrations.saldeo_web.browser import _inspect_previous_period, DOCUMENT_LIST_PATH
        from app.integrations.saldeo_web.settings import SALDEO_ORIGIN

        original = SALDEO_ORIGIN + DOCUMENT_LIST_PATH + '?clientId=42&year=2027&month=1'
        page = Mock(url=original)
        visited = []
        def goto(url, **_kwargs):
            visited.append(url)
            page.url = url
        page.goto.side_effect = goto
        operation = {'company': 'DEMOCO', 'period': 'styczeń 2027'}

        with patch('app.integrations.saldeo_web.browser._inspect_document_list',
                   side_effect=[('unchecked', None), ('complete', None)]) as inspect:
            state, restored = _inspect_previous_period(
                page, self.config(), operation, 'grudzień 2026')

        self.assertEqual(state, 'unchecked')
        self.assertTrue(restored)
        self.assertEqual(visited, [
            SALDEO_ORIGIN + DOCUMENT_LIST_PATH + '?clientId=42&year=2026&month=12',
            original,
        ])
        self.assertEqual(inspect.call_args_list[0].args[2]['period'], 'grudzień 2026')
        self.assertEqual(inspect.call_args_list[1].args[2], operation)

    def test_action_and_navigation_timeouts_never_confirm_completion(self):
        from app.integrations.saldeo_web.browser import _verify_operation
        from app.integrations.saldeo_web.settings import OPERATIONS_ROWS, SALDEO_ORIGIN

        page = Mock(url=SALDEO_ORIGIN + '/biuro/operacje/lista-operacji.hta')
        rows = Mock()
        rows.filter.return_value = rows
        row = Mock()
        rows.nth.return_value = row
        buttons = Mock()
        buttons.count.return_value = 1
        action = Mock()
        action.inner_text.return_value = 'Przejdź'
        buttons.nth.return_value = action
        row.locator.return_value = buttons
        page.locator.side_effect = lambda selector: (
            rows if selector == OPERATIONS_ROWS else self.locator(count=0))
        action.click.return_value = None
        from playwright.sync_api import TimeoutError as PlaywrightTimeout
        page.wait_for_url.side_effect = PlaywrightTimeout('navigation timed out')

        result = _verify_operation(page, self.config(), {
            'row_index': 0, 'company': 'DEMOCO', 'period': 'Październik 2026',
        })

        self.assertEqual(result, ([], 'destination_timeout', True))


class SavedLoginTests(TestCase):
    def config(self):
        return {**DEFAULTS,'username':'synthetic-user','password_enc':'encrypted-test-value',
                'submit_selector':'#submit'}

    def page(self,config):
        page = Mock()
        page.url = config['login_url']
        controls = {}
        for key in ('username_selector','password_selector','submit_selector'):
            control = Mock()
            control.count.return_value = 1
            control.is_visible.return_value = True
            controls[config[key]] = control
        page.locator.side_effect = controls.__getitem__
        return page,controls

    def test_legacy_public_login_defaults_migrate_and_custom_selectors_survive(self):
        from app.integrations.saldeo_web.settings import load
        with patch('app.integrations.saldeo_web.settings.get_setting',
                   return_value='{"login_url":"https://saldeo.brainshare.pl/","submit_selector":""}'):
            config = load()
        self.assertEqual(config['login_url'], 'https://saldeo.brainshare.pl/login/login.hta')
        self.assertEqual(config['submit_selector'], 'button[qa-id="login-button"]')
        with patch('app.integrations.saldeo_web.settings.get_setting',
                   return_value='{"submit_selector":"#custom"}'):
            self.assertEqual(load()['submit_selector'], '#custom')

    def test_stale_public_password_selector_loads_as_default(self):
        import json
        from app.integrations.saldeo_web.settings import load
        from app.remote.secrets import PRESENT
        with patch('app.integrations.saldeo_web.settings.get_setting',
                   return_value=json.dumps({'password_selector': PRESENT})):
            self.assertEqual(load()['password_selector'], DEFAULTS['password_selector'])

    def test_remote_config_keeps_selector_and_server_password_on_save(self):
        import json
        from app.integrations.saldeo_web.settings import save
        from app.remote.configuration import prepare
        from app.remote.secrets import PRESENT, public

        old = {**DEFAULTS, 'username': 'synthetic-user',
               'password_enc': 'synthetic-server-ciphertext'}
        incoming = {**old, 'password_selector': PRESENT, 'password_enc': PRESENT}
        arguments = {'config': incoming}
        with patch('app.integrations.saldeo_web.settings.load', return_value=old):
            prepare('app.integrations.saldeo_web.settings.save', arguments, None, 'test-owner')

        self.assertEqual(arguments['config']['password_selector'], DEFAULTS['password_selector'])
        with patch('app.security.authorization.is_administrator', return_value=True), \
             patch('app.integrations.saldeo_web.settings.load', return_value=old), \
             patch('app.integrations.saldeo_web.settings.set_setting') as set_setting:
            save(arguments['config'], actor_id=1)

        saved = json.loads(set_setting.call_args.args[1])
        self.assertEqual(saved['password_selector'], DEFAULTS['password_selector'])
        self.assertEqual(saved['password_enc'], old['password_enc'])
        exposed = public(saved)
        self.assertEqual(exposed['password_enc'], PRESENT)
        self.assertEqual(exposed['password_selector'], DEFAULTS['password_selector'])
        self.assertNotIn(old['password_enc'], repr(exposed))

        from types import SimpleNamespace
        from app.integrations.saldeo_web.browser import attempt_saved_login
        page, controls = self.page(saved)
        decrypt = Mock(return_value='synthetic-server-password')
        with patch.dict('sys.modules', {'app.utils.crypto': SimpleNamespace(decrypt_password=decrypt)}):
            self.assertTrue(attempt_saved_login(page, saved))
        decrypt.assert_called_once_with(old['password_enc'])
        controls[DEFAULTS['password_selector']].fill.assert_called_once_with('synthetic-server-password')

    def test_public_settings_keep_password_selector_but_mask_password_ciphertext(self):
        from app.remote.secrets import PRESENT, public
        config = {**DEFAULTS, 'password_enc': 'synthetic-server-ciphertext'}

        exposed = public(config)

        self.assertEqual(exposed['password_selector'], DEFAULTS['password_selector'])
        self.assertEqual(exposed['password_enc'], PRESENT)
        self.assertNotIn('synthetic-server-ciphertext', repr(exposed))

    def test_legacy_bell_preset_moves_to_the_full_operations_table(self):
        from app.integrations.saldeo_web.settings import LEGACY_ITEM_SELECTOR, OPERATIONS_NEXT, OPERATIONS_ROWS, SESSION_SELECTOR, load
        import json
        saved = {'item_selector': LEGACY_ITEM_SELECTOR, 'open_selector': SESSION_SELECTOR,
                 'next_selector': '', 'empty_selector': ''}
        with patch('app.integrations.saldeo_web.settings.get_setting', return_value=json.dumps(saved)):
            config = load()
        self.assertEqual(config['item_selector'], OPERATIONS_ROWS)
        self.assertEqual(config['next_selector'], OPERATIONS_NEXT)
        self.assertEqual(config['open_selector'], '')
        with patch('app.integrations.saldeo_web.settings.get_setting',
                   return_value=json.dumps({**saved, 'next_selector': '#custom-next'})):
            config = load()
        self.assertEqual(config['item_selector'], LEGACY_ITEM_SELECTOR)
        self.assertEqual(config['next_selector'], '#custom-next')

    def test_bell_on_another_saldeo_page_moves_to_full_history_and_uses_pagination(self):
        import json
        from app.integrations.saldeo_web.settings import (
            LEGACY_ITEM_SELECTOR, OPERATIONS_NEXT, OPERATIONS_ROWS, OPERATIONS_URL, SALDEO_ORIGIN,
            SESSION_SELECTOR, load,
        )

        saved = {**DEFAULTS, 'history_url': SALDEO_ORIGIN + '/biuro/dokumenty/lista-dokumentow.hta',
                 'item_selector': LEGACY_ITEM_SELECTOR, 'open_selector': SESSION_SELECTOR,
                 'next_selector': '', 'max_pages': 1, 'pause_seconds': 60, 'summary_enabled': True}
        with patch('app.integrations.saldeo_web.settings.get_setting', return_value=json.dumps(saved)):
            config = load()
        self.assertEqual(config['history_url'], OPERATIONS_URL)
        self.assertEqual((config['item_selector'], config['next_selector'], config['open_selector']),
                         (OPERATIONS_ROWS, OPERATIONS_NEXT, ''))
        self.assertEqual(config['max_pages'], DEFAULTS['max_pages'])
        self.assertEqual(config['pause_seconds'], 60)
        self.assertTrue(config['summary_enabled'])

        custom = {**saved, 'next_selector': '#custom-next'}
        with patch('app.integrations.saldeo_web.settings.get_setting', return_value=json.dumps(custom)):
            self.assertEqual(load(), custom)

    def test_saved_navigation_next_selector_moves_to_the_page_number_input(self):
        from app.integrations.saldeo_web.settings import (OPERATIONS_NEXT, OPERATIONS_NEXT_LEGACY, OPERATIONS_ROWS,
                                                          load)
        import json
        # An installation saved before the fix holds the removed next/prev selector; it
        # matched nothing, so every run ended partial. It must be migrated, not kept.
        saved = {'item_selector': OPERATIONS_ROWS, 'open_selector': '', 'next_selector': OPERATIONS_NEXT_LEGACY}
        with patch('app.integrations.saldeo_web.settings.get_setting', return_value=json.dumps(saved)):
            config = load()
        self.assertEqual(config['next_selector'], OPERATIONS_NEXT)
        self.assertEqual(config['item_selector'], OPERATIONS_ROWS)

    def test_standard_operations_list_restores_an_empty_paginator_setting(self):
        from app.integrations.saldeo_web.settings import OPERATIONS_NEXT, OPERATIONS_ROWS, load
        import json

        with patch('app.integrations.saldeo_web.settings.get_setting',
                   return_value=json.dumps({'item_selector': OPERATIONS_ROWS, 'next_selector': ''})):
            self.assertEqual(load()['next_selector'], OPERATIONS_NEXT)

    def test_history_reauthenticates_once_and_reopens_the_history(self):
        from unittest.mock import call
        from app.integrations.saldeo_web.browser import open_authenticated_history
        config = self.config()
        page = Mock(url=config['login_url'])
        marker, login = Mock(), Mock()
        marker.is_visible.return_value = False
        page.locator.side_effect = lambda selector: (marker if selector == config['logged_in_selector'] else login)
        marker.filter.return_value.first = marker
        login.filter.return_value.first = login
        with patch('app.integrations.saldeo_web.browser.attempt_saved_login', return_value=True) as submit:
            self.assertTrue(open_authenticated_history(page, config))
        submit.assert_called_once_with(page, config)
        self.assertEqual(page.goto.call_args_list, [
            call(url, wait_until='domcontentloaded', timeout=45000)
            for url in (config['history_url'], config['login_url'], config['history_url'])
        ])

    def test_history_does_not_submit_credentials_for_a_foreign_redirect(self):
        from app.integrations.saldeo_web.browser import open_authenticated_history
        page = Mock(url='https://different.example.com/')
        with patch('app.integrations.saldeo_web.browser.attempt_saved_login') as submit:
            self.assertFalse(open_authenticated_history(page, self.config()))
        submit.assert_not_called()

    def test_saved_credentials_are_submitted_only_to_the_configured_origin(self):
        from types import SimpleNamespace
        from app.integrations.saldeo_web.browser import attempt_saved_login
        config = self.config()
        page,controls = self.page(config)
        decrypt = Mock(return_value='synthetic-password')
        with patch.dict('sys.modules', {'app.utils.crypto': SimpleNamespace(decrypt_password=decrypt)}):
            self.assertTrue(attempt_saved_login(page,config))
        controls[config['username_selector']].fill.assert_called_once_with('synthetic-user')
        controls[config['password_selector']].fill.assert_called_once_with('synthetic-password')
        controls[config['submit_selector']].click.assert_called_once()
        self.assertEqual(decrypt.call_count,1)
        page.url = 'https://different.example.com/'
        decrypt.reset_mock()
        decrypt.return_value = None
        with patch.dict('sys.modules', {'app.utils.crypto': SimpleNamespace(decrypt_password=decrypt)}):
            self.assertFalse(attempt_saved_login(page,config))
        decrypt.assert_not_called()

    def test_missing_or_ambiguous_controls_leave_manual_login_available(self):
        from app.integrations.saldeo_web.browser import attempt_saved_login
        config = self.config()
        page,controls = self.page(config)
        controls[config['password_selector']].count.return_value = 2
        with patch('app.utils.crypto.decrypt_password') as decrypt:
            self.assertFalse(attempt_saved_login(page,config))
            self.assertFalse(attempt_saved_login(page,{**config,'password_enc':''}))
        decrypt.assert_not_called()
        controls[config['submit_selector']].click.assert_not_called()

    def test_interactive_window_submits_once_and_confirms_session_before_closing(self):
        from types import SimpleNamespace
        from unittest.mock import MagicMock
        from app.integrations.saldeo_web.browser import login_window
        config = self.config()
        page,controls = self.page(config)
        marker = Mock()
        marker.first.is_visible.side_effect = [False,True]
        page.locator.side_effect = lambda selector: marker if selector==config['logged_in_selector'] else controls[selector]
        context = Mock()
        context.pages = [page]
        playwright = MagicMock()
        playwright.return_value.__enter__.return_value.chromium.launch_persistent_context.return_value = context
        lock = MagicMock()
        lock.return_value.__enter__.return_value = True
        with patch.dict('sys.modules',{'playwright.sync_api':SimpleNamespace(sync_playwright=playwright)}), \
             patch('app.integrations.saldeo_web.browser.browser_lock',lock), \
             patch('app.integrations.saldeo_web.browser.profile_path',return_value='synthetic-profile'), \
             patch('app.integrations.saldeo_web.browser.resolve_browser',return_value='browser.exe'), \
             patch('app.integrations.saldeo_web.settings.load',return_value=config), \
             patch('app.integrations.saldeo_web.browser.remember_login_fields',return_value=True), \
             patch('app.integrations.saldeo_web.browser._confirm_history',return_value=True) as confirm, \
             patch('app.utils.crypto.decrypt_password',return_value='synthetic-password'):
            self.assertTrue(login_window(actor_id=1))
        # The header marker is confirmed by opening the operations list before reporting success.
        self.assertEqual(confirm.call_count, 1)
        controls[config['submit_selector']].click.assert_called_once()
        context.close.assert_called_once()
