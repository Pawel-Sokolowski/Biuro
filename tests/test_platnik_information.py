"""Synthetic Płatnik information updates exercise only documented UI controls."""
from contextlib import nullcontext
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, call, patch

from app.integrations.platnik import gui_information as information
from app.integrations.platnik.gui_evidence import ReadError


EXE = Path('p2.exe')
PID = 91
WINFORMS = 'WindowsForms10.Window.8.app.0.fixture'
WINFORMS_BUTTON = 'WindowsForms10.BUTTON.app.0.fixture'


def control(text, *, classname='TCorelButton', handle=1, pid=PID, enabled=True, children=()):
    widget = Mock(handle=handle, element_info=SimpleNamespace(class_name=classname))
    widget.window_text.return_value = text
    widget.is_visible.return_value = True
    widget.is_enabled.return_value = enabled
    widget.process_id.return_value = pid
    widget.descendants.return_value = list(children)
    widget.wrapper_object.return_value = widget
    return widget


class PlatnikInformationTests(TestCase):
    def setUp(self):
        self.main = control('Płatnik', classname='main')
        for name, options in (
            ('filing_config', {'return_value': {'executable': EXE}}),
            ('main_window', {'return_value': self.main}),
            ('process_image', {'return_value': EXE}),
            ('accessible_window', {'side_effect': lambda window: window}),
            ('sleep', {}),
        ):
            self.enterContext(patch.object(information, name, **options))
        self.windows = self.enterContext(patch.object(information, 'desktop_windows'))
        self.menu = self.enterContext(patch.object(information, 'post_menu'))
        self.press = self.enterContext(patch.object(information, 'press_button'))

    def test_clicks_download_and_closes_only_the_verified_result(self):
        download = control('&Pobierz aktualizację')
        ready = control(information.UPDATE_TITLE, handle=2, children=[download])
        close = control('Zamknij')
        report = control(information.UPDATE_TITLE, handle=2,
                         children=[control(information.REPORT), close])
        self.windows.side_effect = [
            [self.main], [self.main, ready], [self.main, report], [self.main, report], [self.main],
        ]

        self.assertIn('wyświetlił wynik aktualizacji', information.download_information())
        self.menu.assert_called_once_with(self.main, 'Administracja', 'Aktualizuj komponenty programu i dane płatnika')
        self.assertEqual(self.press.call_args_list, [call(ready, download), call(report, close)])

    def test_batch_closes_captured_update_result_and_continues_to_next_payer(self):
        payers = [{'symbol': name, 'nip': '1234567890'} for name in ('Alpha', 'Zebra')]
        download = control('Pobierz aktualizacje', handle=3)
        ready = control('', classname='TfAktualizacja', handle=2, children=[
            download, control(information.REPORT, enabled=False), control('Anuluj'),
        ])
        report = control('', classname='TfAktualizacja', handle=2, children=[
            control('Zamknij', handle=download.handle), control(information.REPORT),
            control('Anuluj', enabled=False), control('Zamknij', classname=''),
        ])
        next_report = control('', classname='TfAktualizacja', handle=4, children=report.descendants())
        self.windows.side_effect = [
            [self.main], [self.main], [self.main, ready], [self.main, report], [self.main, report], [self.main],
            [self.main], [self.main], [self.main, next_report], [self.main, next_report], [self.main],
        ]
        engine = Mock()
        with patch.object(information, 'menu_ocr', return_value=nullcontext(engine)), \
             patch.object(information, 'select_company') as select, \
             patch.dict('sys.modules', {'pywinauto.win32defines': SimpleNamespace(WM_CLOSE=0x0010)}):
            result = information.download_all_information(payers)

        self.assertIsNone(result['error'])
        self.assertEqual((result['finished'], result['remaining']), (2, []))
        self.assertEqual(select.call_args_list, [call(self.main, payer, engine, open_sent_sets=False, picker=None)
                                                 for payer in payers])
        self.press.assert_called_once_with(ready, download)
        report.post_message.assert_called_once_with(0x0010)
        next_report.post_message.assert_called_once_with(0x0010)

    def test_update_with_active_cancel_is_not_a_completed_result(self):
        running = control(information.UPDATE_TITLE, classname='TfAktualizacja', children=[
            control('Zamknij'), control(information.REPORT), control('Anuluj'),
        ])

        self.assertFalse(information._is_update_result(running))

    def test_report_confirms_current_data_only_when_all_three_statuses_match(self):
        dialog = control(information.UPDATE_TITLE)
        rows = ['Komponenty i słowniki programu', 'Dane w rejestrze płatnika',
                'Statusy przetworzenia dokumentów']
        lines = [[(row, (12, 30 * index, 250, 12))] for index, row in enumerate(rows)]
        lines.extend([[(status, (300, 30 * index, 55, 12))]
                      for index, status in enumerate(('aktualne', 'zaktualizowano', 'aktualne'))])
        with patch.object(information, 'read_control', return_value=lines) as read:
            self.assertTrue(information._report_confirms_update(dialog, Mock()))
            read.return_value[-1] = [('błąd', (300, 60, 55, 12))]
            self.assertFalse(information._report_confirms_update(dialog, Mock()))

    def test_batch_records_confirmed_payer_before_switching_to_the_next(self):
        payers = [{'symbol': name, 'nip': '1234567890'} for name in ('Alpha', 'Bravo', 'Charlie')]
        self.windows.return_value = [self.main]
        actions = Mock()
        actions.update.side_effect = [
            information._UpdateOutcome('raport', True, True, confirmed=True),
            information._UpdateOutcome('pominięto', True, True, skipped=True),
            information._UpdateOutcome('raport', True, True),
        ]
        with (patch.object(information, 'menu_ocr', return_value=nullcontext(Mock())),
              patch.object(information, 'select_company', actions.select),
              patch.object(information, '_download_for_current', actions.update)):
            information.download_all_information(payers, record_confirmed=actions.remember)

        actions.remember.assert_called_once_with(payers[0])
        self.assertEqual([entry[0] for entry in actions.mock_calls],
                         ['select', 'update', 'remember', 'select', 'update', 'select', 'update'])

    def test_already_current_notice_is_acknowledged_and_verified_result_closed(self):
        download = control('Pobierz aktualizację')
        ready = control('', classname='TfAktualizacja', handle=2, children=[download])
        ok = control('OK', classname='Button')
        already_current = control('Płatnik', classname='#32770', handle=3, children=[
            control('Dane płatnika są już aktualne.', classname='Static'), ok,
        ])
        close = control('Zamknij')
        report = control('', classname='TfAktualizacja', handle=2,
                         children=[control(information.REPORT), close])
        self.windows.side_effect = [
            [self.main], [self.main, ready], [self.main, report, already_current],
            [self.main, report], [self.main, report], [self.main],
        ]

        outcome = information._download_for_current(self.main, EXE, close_result=True)

        self.assertEqual(outcome.message, 'Dane płatnika są aktualne.')
        self.assertTrue(outcome.ready_for_next)
        self.assertEqual(self.press.call_args_list, [
            call(ready, download), call(already_current, ok), call(report, close),
        ])

    def test_current_data_match_does_not_accept_outdated_data_prompt(self):
        current = control('Płatnik', classname='#32770', children=[
            control('Dane płatnika są aktualne.', classname='Static'),
        ])
        outdated = control('Płatnik', classname='#32770', children=[
            control(information.UPDATE_QUESTION, classname='Static'),
        ])

        self.assertTrue(information._is_current_data_notice(current))
        self.assertFalse(information._is_current_data_notice(outdated))

    def test_waits_for_slow_update_to_reach_report(self):
        clock = [0]
        closed = [False]
        download = control('Pobierz aktualizację')
        ready = control('', classname='TfAktualizacja', handle=2, children=[download])
        running = control('', classname='TfAktualizacja', handle=2, enabled=False)
        close = control('Zamknij')
        report = control('', classname='TfAktualizacja', handle=2,
                         children=[control(information.REPORT), close])
        calls = [0]

        def desktop_windows():
            calls[0] += 1
            if calls[0] == 1:
                return [self.main]
            if calls[0] == 2:
                return [self.main, ready]
            if closed[0]:
                return [self.main]
            return [self.main, report if clock[0] >= 100 else running]

        self.windows.side_effect = desktop_windows
        self.press.side_effect = lambda _window, button: closed.__setitem__(0, button is close)
        with patch.object(information, 'monotonic', side_effect=lambda: clock[0]), \
                patch.object(information, 'sleep',
                             side_effect=lambda _seconds: clock.__setitem__(0, clock[0] + 20)):
            result = information.download_information()

        self.assertIn('wyświetlił wynik aktualizacji', result)
        self.assertEqual(self.press.call_args_list, [call(ready, download), call(report, close)])

    def test_stops_for_payer_consent_or_pin_without_clicking_other_buttons(self):
        download = control('Pobierz aktualizację')
        ready = control(information.UPDATE_TITLE, handle=2, children=[download])
        confirmation = control('Pobieranie danych z ZUS', handle=3, children=[control('Podpisz'), control('Wyślij')])
        self.windows.side_effect = [[self.main], [self.main, ready], [self.main, ready, confirmation]]

        self.assertEqual(information.download_information(), information.MANUAL)
        self.press.assert_called_once_with(ready, download)

    def test_authorizes_download_with_saved_pin_and_sends_only_the_access_request(self):
        download = control('Pobierz aktualizację')
        ready = control('', classname='TfAktualizacja', handle=2, children=[download])
        running = control('', classname='TfAktualizacja', handle=2, enabled=False)
        yes = control('&Tak', classname='Button')
        consent = control('Płatnik', classname='#32770', handle=3, children=[
            control(information.UPDATE_QUESTION.replace('. ', '.\r\n'), classname='Static'),
            yes, control('&Nie', classname='Button'),
        ])
        sign = control('Podpisz')
        send = control('Wyślij')
        markers = [control('Pokaż zawartość'), control('Raport z podpisu'), control('Anuluj')]
        request = control('', classname='TFrmPobieranieDanychZUS', handle=4, children=[*markers, sign])
        signing = control('', classname='TFrmPobieranieDanychZUS', handle=4, enabled=False, children=markers)
        signed = control('', classname='TFrmPobieranieDanychZUS', handle=4, children=[*markers, send])
        pin = control('', classname='TFrmDlgNPin', handle=5)
        close = control('Zamknij')
        report = control('', classname='TfAktualizacja', handle=2,
                         children=[control(information.REPORT), close])
        self.windows.side_effect = [
            [self.main], [self.main, ready], [self.main, running, consent], [self.main, running, request],
            [self.main, running, signing, pin], [self.main, running, signing, pin],
            [self.main, running, signed], [self.main, report], [self.main, report], [self.main],
        ]

        with patch.object(information, 'read_pin', return_value='fixture') as saved, \
                patch.object(information, 'submit_pin') as submit:
            self.assertIn('wyświetlił wynik aktualizacji', information.download_information())

        saved.assert_called_once_with()
        submit.assert_called_once_with(pin, 'fixture')
        self.assertEqual(self.press.call_args_list, [
            call(ready, download), call(consent, yes), call(request, sign), call(signed, send), call(report, close),
        ])

    def test_acknowledges_ok_only_notice_blocking_the_data_request(self):
        request = control('', classname='TFrmPobieranieDanychZUS', handle=3, enabled=False, children=[
            control('Pokaż zawartość'), control('Raport z podpisu'), control('Anuluj'), control('Podpisz'),
        ])
        ok = control('OK', classname='Button')
        notice = control('Płatnik', classname='#32770', handle=4, children=[ok])
        authorization = information._DownloadAuthorization()

        self.assertTrue(authorization.advance(notice, [request, notice]))

        self.press.assert_called_once_with(notice, ok)

    def test_does_not_acknowledge_choice_dialog_blocking_the_data_request(self):
        request = control('', classname='TFrmPobieranieDanychZUS', handle=3, enabled=False, children=[
            control('Pokaż zawartość'), control('Raport z podpisu'), control('Anuluj'), control('Podpisz'),
        ])
        notice = control('Płatnik', classname='#32770', handle=4, children=[
            control('OK', classname='Button'), control('Nie', classname='Button'),
        ])
        authorization = information._DownloadAuthorization()

        self.assertFalse(authorization.advance(notice, [request, notice]))

        self.press.assert_not_called()

    def test_batch_cancels_non_sendable_request_closes_result_and_continues(self):
        payers = [{'symbol': name, 'nip': '1234567890'} for name in ('Zebra', 'Alpha')]
        download_first = control('Pobierz aktualizację')
        ready_first = control(information.UPDATE_TITLE, handle=2, children=[download_first])
        running_first = control(information.UPDATE_TITLE, handle=2, enabled=False)
        cancel = control('Anuluj')
        request = control('', classname='TFrmPobieranieDanychZUS', handle=3, children=[
            control('Pokaż zawartość'), control('Raport z podpisu'), cancel,
            control('Podpisz', enabled=False),
            control('W bazie programu Płatnik brak danych wymaganych do weryfikacji.', classname='Static'),
        ])
        close_first = control('Zamknij')
        report_first = control(information.UPDATE_TITLE, handle=2,
                               children=[control(information.REPORT), close_first])
        download_second = control('Pobierz aktualizację')
        ready_second = control(information.UPDATE_TITLE, handle=4, children=[download_second])
        close_second = control('Zamknij')
        report_second = control(information.UPDATE_TITLE, handle=4,
                                children=[control(information.REPORT), close_second])
        self.windows.side_effect = [
            [self.main], [self.main], [self.main, ready_first], [self.main, running_first, request],
            [self.main, report_first], [self.main, report_first], [self.main],
            [self.main], [self.main], [self.main, ready_second], [self.main, report_second],
            [self.main, report_second], [self.main],
        ]
        progress = Mock()
        with patch.object(information, 'menu_ocr', return_value=nullcontext(Mock())), \
                patch.object(information, 'select_company'):
            result = information.download_all_information(payers, progress=progress)

        self.assertEqual((result['finished'], result['skipped'], result['unavailable'],
                          result['remaining'], result['error']),
                         (2, 1, ['Alpha'], [], None))
        self.assertIn('Pominięto bez danych do wysyłki: 1', result['message'])
        self.assertEqual(progress.call_args_list, [call(1, 2, 'Alpha'), call(2, 2, 'Zebra')])
        self.assertEqual(self.press.call_args_list, [
            call(ready_first, download_first), call(request, cancel), call(report_first, close_first),
            call(ready_second, download_second), call(report_second, close_second),
        ])

    def test_observes_no_send_state_before_deciding_to_cancel(self):
        request = control('', classname='TFrmPobieranieDanychZUS', handle=3, children=[
            control('Pokaż zawartość'), control('Raport z podpisu'), control('Anuluj'),
            control('Podpisz', enabled=False),
        ])
        authorization = information._DownloadAuthorization()

        self.assertTrue(authorization.advance(request, [request]))
        self.assertFalse(authorization.skipped)
        self.assertIsNotNone(authorization.no_send_since)
        self.press.assert_not_called()

    def test_cancels_non_sendable_request_when_no_agreement_control_exists(self):
        cancel = control('Anuluj')
        request = control('', classname='TFrmPobieranieDanychZUS', handle=3, children=[
            control('Pokaż zawartość'), control('Raport z podpisu'), cancel,
            control('Podpisz', enabled=False),
        ])
        authorization = information._DownloadAuthorization()
        clock = [0]
        with patch.object(information, 'monotonic', side_effect=lambda: clock[0]):
            self.assertTrue(authorization.advance(request, [request]))
            clock[0] = information.NO_AGREEMENT_CONFIRMATION_SECONDS - 0.1
            self.assertTrue(authorization.advance(request, [request]))
            clock[0] = information.NO_AGREEMENT_CONFIRMATION_SECONDS
            self.assertTrue(authorization.advance(request, [request]))

        self.assertTrue(authorization.skipped)
        self.assertIn('nie udostępnił opcji wysyłki', authorization.message)
        self.press.assert_called_once_with(request, cancel)

    def test_transient_no_send_state_resets_when_send_button_appears(self):
        cancel = control('Anuluj')
        markers = [control('Pokaż zawartość'), control('Raport z podpisu'), cancel]
        request = control('', classname='TFrmPobieranieDanychZUS', handle=3, children=[
            *markers, control('Podpisz', enabled=False),
        ])
        authorization = information._DownloadAuthorization()
        clock = [0]
        with patch.object(information, 'monotonic', side_effect=lambda: clock[0]):
            self.assertTrue(authorization.advance(request, [request]))
            clock[0] = 3
            send = control('Wyślij')
            request.descendants.return_value = [*markers, send]
            self.assertTrue(authorization.advance(request, [request]))

        self.assertFalse(authorization.skipped)
        self.assertIsNone(authorization.no_send_since)
        self.assertTrue(authorization.sent)
        self.press.assert_called_once_with(request, send)

    def test_checks_access_rules_before_signing_and_sends_only_when_enabled(self):
        cancel = control('Anuluj')
        report = control('Raport z podpisu')
        markers = [control('Pokaż zawartość'), report, cancel]
        request = control('', classname='TFrmPobieranieDanychZUS', handle=3)
        agreement = control('', classname='TdxCheckEdit')
        disabled_sign = control('Podpisz', enabled=False)
        uia_request = control('', classname='TFrmPobieranieDanychZUS', handle=3, children=[
            *markers, agreement, disabled_sign,
        ])
        authorization = information._DownloadAuthorization()
        with patch.object(information, 'accessible_window', return_value=uia_request), \
             patch.object(information, 'click_accessible') as click_checkbox:
            self.assertTrue(authorization.advance(request, [request]))
            click_checkbox.assert_called_once_with(request, agreement)

            sign = control('Podpisz')
            uia_request.descendants.return_value = [*markers, agreement, sign]
            self.assertTrue(authorization.advance(request, [request]))
            send = control('Wyślij')
            uia_request.descendants.return_value = [*markers, agreement, send]
            self.assertTrue(authorization.advance(request, [request]))

        self.assertEqual(self.press.call_args_list, [call(request, sign), call(request, send)])
        self.assertTrue(authorization.sent)

    def test_waits_for_the_agreement_click_to_enable_signing_before_skipping(self):
        cancel = control('Anuluj')
        agreement = control('', classname='TdxCheckEdit')
        request = control('', classname='TFrmPobieranieDanychZUS', handle=3, children=[
            control('Pokaż zawartość'), control('Raport z podpisu'), cancel,
            control('Podpisz', enabled=False), agreement,
        ])
        authorization = information._DownloadAuthorization()
        clock = [0]
        with patch.object(information, 'monotonic', side_effect=lambda: clock[0]), \
             patch.object(information, 'click_accessible') as click_checkbox:
            self.assertTrue(authorization.advance(request, [request]))
            click_checkbox.assert_called_once_with(request, agreement)
            clock[0] = 3
            self.assertTrue(authorization.advance(request, [request]))
            self.assertFalse(authorization.skipped)
            clock[0] = information.AGREEMENT_SETTLE_SECONDS
            self.assertTrue(authorization.advance(request, [request]))

        self.assertTrue(authorization.skipped)
        self.press.assert_called_once_with(request, cancel)

    def test_unrelated_confirmation_never_uses_saved_pin_or_clicks_yes(self):
        download = control('Pobierz aktualizacje')
        ready = control('', classname='TfAktualizacja', handle=2, children=[download])
        running = control('', classname='TfAktualizacja', handle=2, enabled=False)
        consent = control('Płatnik', classname='#32770', handle=3, children=[
            control('Czy chcesz wysłać dokumenty?', classname='Static'),
            control('Tak', classname='Button'), control('Nie', classname='Button'),
        ])
        self.windows.side_effect = [[self.main], [self.main, ready], [self.main, running, consent]]
        with patch.object(information, 'read_pin') as saved:
            self.assertEqual(information.download_information(), information.MANUAL)
        saved.assert_not_called()
        self.press.assert_called_once_with(ready, download)

    def test_observes_winforms_updater_that_starts_with_menu_command(self):
        report = control('Zapisz raport', classname=WINFORMS_BUTTON, enabled=False)
        abort = control('Przerwij', classname=WINFORMS_BUTTON)
        titlebar_close = control('Zamknij', classname='')
        running = control('Inny tytuł aktualizacji', classname=WINFORMS, handle=2,
                          children=[report, abort, titlebar_close])
        close = control('Zamknij', classname=WINFORMS_BUTTON)
        finished = control('Inny tytuł aktualizacji', classname=WINFORMS, handle=2,
                           children=[report, close, titlebar_close])
        popup = control('', classname='#32768', handle=3)
        shadow = control('', classname='SysShadow', handle=4)
        background = control('', classname='Internet Explorer_Hidden', handle=5)
        self.windows.side_effect = [[self.main, background], [self.main, popup, shadow, running, background],
                                    [self.main, running, background], [self.main, finished, background],
                                    [self.main, finished, background], [self.main, background]]

        win32gui = Mock(IsChild=Mock(return_value=True), IsWindowVisible=Mock(return_value=True),
                        IsWindowEnabled=Mock(return_value=True))
        with patch.dict('sys.modules', {'win32gui': win32gui}), \
                patch.object(information, 'click_accessible', return_value=True) as click:
            self.assertIn('wyświetlił wynik aktualizacji', information.download_information())
        click.assert_called_once_with(finished, close, child=close.handle)
        self.press.assert_not_called()

    def test_ignores_matching_download_dialog_in_another_process(self):
        foreign = control(information.UPDATE_TITLE, handle=2, pid=PID + 1, children=[control('Pobierz aktualizację')])
        self.windows.return_value = [self.main, foreign]
        with patch.object(information, 'monotonic', side_effect=[0, 0, 20]):
            with self.assertRaisesRegex(ReadError, 'ScreenUnavailable'):
                information.download_information()
        self.press.assert_not_called()

    def test_drawn_menu_fallback_uses_only_exact_update_command(self):
        toolbar, popup = Mock(), Mock()
        self.main.descendants.return_value = [toolbar]
        self.menu.side_effect = ReadError('ProfileMismatch')
        with patch.object(information, 'open_accessible_menu', return_value=False) as uia, \
             patch.object(information, 'menu_popups', side_effect=[[], [popup]]), \
             patch.object(information, 'click_caption', return_value=True) as click:
            information._open_update_menu(self.main)
        uia.assert_called_once_with(self.main, information.ACTION, heading=information.MENU)
        self.assertEqual(click.call_args_list, [
            call(PID, [toolbar], (information.MENU,), entire_line=False),
            call(PID, [popup], (information.ACTION,)),
        ])

    def test_batch_closes_only_verified_content_button_before_next_payer(self):
        download = control('Pobierz aktualizację')
        ready = control(information.UPDATE_TITLE, handle=2, children=[download])
        close = control('Zamknij', handle=3)
        misleading = control('Zamknij', classname='', handle=4)
        report = control(information.UPDATE_TITLE, handle=2,
                         children=[control('Przebieg aktualizacji'), close, misleading])
        self.windows.side_effect = [[self.main], [self.main, ready], [self.main, report], [self.main, report], [self.main]]

        outcome = information._download_for_current(self.main, EXE, close_result=True)

        self.assertTrue(outcome.report_reached)
        self.assertTrue(outcome.ready_for_next)
        self.assertEqual(self.press.call_args_list, [call(ready, download), call(report, close)])

    def test_deadline_notice_is_acknowledged_during_download_even_if_updater_is_enabled(self):
        download = control('Pobierz aktualizację')
        ready = control('', classname='TfAktualizacja', handle=2, children=[download])
        running = control('', classname='TfAktualizacja', handle=2)
        notice = control('Informacja', classname='TfKomunikatBox', handle=3)
        close = control('Zamknij')
        report = control('', classname='TfAktualizacja', handle=2,
                         children=[control(information.REPORT), close])
        engine = Mock()
        self.windows.side_effect = [
            [self.main], [self.main, ready], [self.main, running, notice],
            [self.main, running], [self.main, report], [self.main, report], [self.main],
        ]

        with patch.object(information, 'acknowledge_correction_deadline_notice', return_value=True) as acknowledge:
            outcome = information._download_for_current(self.main, EXE, close_result=True, engine=engine)

        self.assertTrue(outcome.ready_for_next)
        acknowledge.assert_called_once_with(notice, engine)
        self.assertEqual(self.press.call_args_list, [call(ready, download), call(report, close)])

    def test_deadline_notice_is_acknowledged_if_update_window_temporarily_disappears(self):
        download = control('Pobierz aktualizację')
        ready = control('', classname='TfAktualizacja', handle=2, children=[download])
        notice = control('Informacja', classname='TfKomunikatBox', handle=3)
        close = control('Zamknij')
        report = control('', classname='TfAktualizacja', handle=2,
                         children=[control(information.REPORT), close])
        engine = Mock()
        self.windows.side_effect = [
            [self.main], [self.main, ready], [self.main, notice],
            [self.main, report], [self.main, report], [self.main],
        ]

        with patch.object(information, 'acknowledge_correction_deadline_notice', return_value=True) as acknowledge:
            outcome = information._download_for_current(self.main, EXE, close_result=True, engine=engine)

        self.assertTrue(outcome.ready_for_next)
        acknowledge.assert_called_once_with(notice, engine)
        self.assertEqual(self.press.call_args_list, [call(ready, download), call(report, close)])

    def test_deadline_notice_retries_before_handing_off_to_operator(self):
        download = control('Pobierz aktualizację')
        ready = control('', classname='TfAktualizacja', handle=2, children=[download])
        notice = control('Informacja', classname='TfKomunikatBox', handle=3)
        close = control('Zamknij')
        report = control('', classname='TfAktualizacja', handle=2,
                         children=[control(information.REPORT), close])
        self.windows.side_effect = [[self.main], [self.main, ready], [self.main, notice], [self.main, notice],
                                    [self.main, report], [self.main, report], [self.main]]
        clock = [0]
        with patch.object(information, 'monotonic', side_effect=lambda: clock[0]), \
             patch.object(information, 'sleep', side_effect=lambda _: clock.__setitem__(0, clock[0] + 1)), \
             patch.object(information, 'acknowledge_correction_deadline_notice',
                          side_effect=[False, True]) as acknowledge:
            outcome = information._download_for_current(self.main, EXE, close_result=True, engine=Mock())
        self.assertTrue(outcome.ready_for_next)
        self.assertEqual(acknowledge.call_count, 2)

    def test_batch_revalidates_report_before_pressing_close(self):
        download = control('Pobierz aktualizację')
        ready = control(information.UPDATE_TITLE, handle=2, children=[download])
        report = control(information.UPDATE_TITLE, handle=2,
                         children=[control('Przebieg aktualizacji'), control('Zamknij')])
        changed = control(information.UPDATE_TITLE, handle=2,
                          children=[control('Przebieg aktualizacji'), control('Przerwij')])
        self.windows.side_effect = [[self.main], [self.main, ready], [self.main, report], [self.main, changed]]

        outcome = information._download_for_current(self.main, EXE, close_result=True)

        self.assertTrue(outcome.report_reached)
        self.assertFalse(outcome.ready_for_next)
        self.press.assert_called_once_with(ready, download)

    def test_batch_skips_missing_row_and_preserves_interrupted_payer(self):
        payers = [{'symbol': name, 'nip': '1234567890'} for name in ('Pierwszy', 'Drugi', 'Trzeci')]
        ordered = [payers[1], payers[0], payers[2]]
        engine = Mock()
        progress = Mock()
        self.windows.return_value = [self.main]
        with patch.object(information, 'menu_ocr', return_value=nullcontext(engine)), \
             patch.object(information, 'select_company', side_effect=[information.RowNotFound, None, None]) as select, \
             patch.object(information, '_download_for_current', side_effect=[
                 information._UpdateOutcome('raport', True, True), information._UpdateOutcome(information.MANUAL),
             ]) as read:
            result = information.download_all_information(payers, progress=progress)

        self.assertEqual(result, {'total': 3, 'finished': 1, 'not_found': 1, 'skipped': 0,
                                  'unavailable': ['Drugi'], 'remaining': ordered[2:],
                                  'error': None, 'message': information.MANUAL, 'interrupted': True})
        self.assertEqual(progress.call_args_list, [call(1, 3, 'Drugi'), call(2, 3, 'Pierwszy'), call(3, 3, 'Trzeci')])
        self.assertEqual(select.call_args_list, [call(self.main, payer, engine, open_sent_sets=False, picker=None)
                                                 for payer in ordered])
        self.assertEqual(read.call_args_list, [
            call(self.main, EXE, close_result=True, wait_for_operator=True, notice=None, stop=None, engine=engine),
        ] * 2)

    def test_batch_excludes_completed_report_even_when_closing_fails(self):
        payers = [{'symbol': name, 'nip': '1234567890'} for name in ('Pierwszy', 'Drugi')]
        self.windows.return_value = [self.main]
        with patch.object(information, 'menu_ocr', return_value=nullcontext(Mock())), \
             patch.object(information, 'select_company') as select, \
             patch.object(information, '_download_for_current',
                          return_value=information._UpdateOutcome('Zamknij raport.', report_reached=True)):
            result = information.download_all_information(payers)

        self.assertEqual((result['finished'], result['remaining'], result['message']),
                         (1, [payers[0]], 'Zamknij raport.'))
        select.assert_called_once()

    def test_batch_accepts_the_open_payer_registry_when_the_main_window_is_disabled(self):
        payer = {'symbol': 'Test payer', 'nip': '1234567890'}
        picker = control('Rejestr płatników', classname=information.PAYER_PICKER_CLASS, handle=19)
        self.main.is_enabled.return_value = False
        self.windows.return_value = [self.main, picker]
        engine = Mock()
        with (patch.object(information, 'menu_ocr', return_value=nullcontext(engine)),
              patch.object(information, 'select_company') as select,
              patch.object(information, '_download_for_current',
                           return_value=information._UpdateOutcome('raport', True, True))):
            result = information.download_all_information([payer])

        self.assertIsNone(result['error'])
        select.assert_called_once_with(self.main, payer, engine, open_sent_sets=False, picker=picker)

    def test_stop_waits_until_current_payer_report_is_closed(self):
        payers = [{'symbol': name, 'nip': '1234567890'} for name in ('Pierwszy', 'Drugi')]
        stop = Event()
        self.windows.return_value = [self.main]

        def finish(*args, **kwargs):
            stop.set()
            return information._UpdateOutcome('raport', True, True)

        with patch.object(information, 'menu_ocr', return_value=nullcontext(Mock())), \
             patch.object(information, 'select_company') as select, \
             patch.object(information, '_download_for_current', side_effect=finish):
            result = information.download_all_information(payers, stop=stop)

        self.assertEqual((result['finished'], result['remaining'], result['error']), (1, [payers[0]], None))
        self.assertIn('Przerwano', result['message'])
        select.assert_called_once()

    def test_batch_retains_progress_on_an_unexpected_desktop_exception(self):
        payers = [{'symbol': name, 'nip': '1234567890'} for name in ('Pierwszy', 'Drugi')]
        self.windows.return_value = [self.main]
        with patch.object(information, 'menu_ocr', return_value=nullcontext(Mock())), \
             patch.object(information, 'select_company', side_effect=[None, RuntimeError('UIA fixture error')]), \
             patch.object(information, '_download_for_current', return_value=information._UpdateOutcome('raport', True, True)):
            result = information.download_all_information(payers)

        self.assertEqual((result['finished'], result['remaining']), (1, [payers[0]]))
        self.assertIn('Sprawdź bieżące okno', result['error'])

    def test_batch_waits_for_manual_prompts_then_finishes_same_update(self):
        notice = Mock()
        download = control('Pobierz aktualizacje')
        ready = control('Lokalny tytuł Płatnika', classname='TfAktualizacja', handle=2, children=[download])
        running = control('', classname='TfAktualizacja', handle=2, enabled=False)
        consent = control('Potwierdzenie', classname='#32770', handle=3, children=[control('Tak')])
        pin = control('PIN', classname='TFrmDlgNPin', handle=4, children=[control('OK')])
        close = control('Zamknij', handle=5)
        report = control('', classname='TfAktualizacja', handle=2, children=[control(information.REPORT), close])
        self.windows.side_effect = [[self.main], [self.main, ready], [self.main, running, consent],
                                    [self.main, running], [self.main, running, pin],
                                    [self.main, report], [self.main, report], [self.main]]

        outcome = information._download_for_current(self.main, EXE, close_result=True, wait_for_operator=True,
                                                    notice=notice)

        self.assertTrue(outcome.ready_for_next)
        notice.assert_called_once()
        self.assertEqual(self.press.call_args_list, [call(ready, download), call(report, close)])

    def test_batch_can_stop_waiting_without_touching_operator_prompt(self):
        stop = Event()
        download = control('Pobierz aktualizacje')
        ready = control('', classname='TfAktualizacja', handle=2, children=[download])
        running = control('', classname='TfAktualizacja', handle=2, enabled=False)
        signature = control('', classname='TFrmPobieranieDanychZUS', handle=3, children=[control('Podpisz')])
        self.windows.side_effect = [[self.main], [self.main, ready],
                                    [self.main, running, signature], [self.main, running, signature]]

        outcome = information._download_for_current(self.main, EXE, close_result=True, wait_for_operator=True, stop=stop,
                                                    notice=lambda _message: stop.set())

        self.assertFalse(outcome.report_reached)
        self.assertIn('Przerwano', outcome.message)
        self.press.assert_called_once_with(ready, download)

    def test_batch_never_waits_through_prompt_after_confirmed_dialog_is_gone(self):
        notice = Mock()
        download = control('Pobierz aktualizacje')
        ready = control('', classname='TfAktualizacja', handle=2, children=[download])
        prompt = control('', classname='#32770', handle=3, children=[control('OK')])
        self.windows.side_effect = [[self.main], [self.main, ready], [self.main, prompt]]

        outcome = information._download_for_current(self.main, EXE, close_result=True, notice=notice)

        self.assertEqual(outcome, information._UpdateOutcome(information.MANUAL))
        notice.assert_not_called()
        self.press.assert_called_once_with(ready, download)
