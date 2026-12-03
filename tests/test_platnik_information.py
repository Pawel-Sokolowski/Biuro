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

    def test_clicks_only_download_and_leaves_result_visible(self):
        download = control('&Pobierz aktualizację')
        ready = control(information.UPDATE_TITLE, handle=2, children=[download, control('Wyślij')])
        report = control(information.UPDATE_TITLE, handle=2, children=[control('Przebieg aktualizacji'), control('Zamknij')])
        self.windows.side_effect = [[self.main], [self.main, ready], [self.main, report]]

        self.assertIn('wyświetlił wynik aktualizacji', information.download_information())
        self.menu.assert_called_once_with(self.main, 'Administracja', 'Aktualizuj komponenty programu i dane płatnika')
        self.press.assert_called_once_with(ready, download)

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
        report = control('', classname='TfAktualizacja', handle=2,
                         children=[control(information.REPORT), control('Zamknij')])
        self.windows.side_effect = [
            [self.main], [self.main, ready], [self.main, running, consent], [self.main, running, request],
            [self.main, running, signing, pin], [self.main, running, signing, pin],
            [self.main, running, signed], [self.main, report],
        ]

        with patch.object(information, 'read_pin', return_value='fixture') as saved, \
                patch.object(information, 'submit_pin') as submit:
            self.assertIn('wyświetlił wynik aktualizacji', information.download_information())

        saved.assert_called_once_with()
        submit.assert_called_once_with(pin, 'fixture')
        self.assertEqual(self.press.call_args_list, [
            call(ready, download), call(consent, yes), call(request, sign), call(signed, send),
        ])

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
        finished = control('Inny tytuł aktualizacji', classname=WINFORMS, handle=2,
                           children=[report, control('Zamknij', classname=WINFORMS_BUTTON), titlebar_close])
        popup = control('', classname='#32768', handle=3)
        shadow = control('', classname='SysShadow', handle=4)
        background = control('', classname='Internet Explorer_Hidden', handle=5)
        self.windows.side_effect = [[self.main, background], [self.main, popup, shadow, running, background],
                                    [self.main, running, background], [self.main, finished, background]]

        self.assertIn('wyświetlił wynik aktualizacji', information.download_information())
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
        engine = Mock()
        progress = Mock()
        self.windows.return_value = [self.main]
        with patch.object(information, 'menu_ocr', return_value=nullcontext(engine)), \
             patch.object(information, 'select_company', side_effect=[information.RowNotFound, None, None]) as select, \
             patch.object(information, '_download_for_current', side_effect=[
                 information._UpdateOutcome('raport', True, True), information._UpdateOutcome(information.MANUAL),
             ]) as read:
            result = information.download_all_information(payers, progress=progress)

        self.assertEqual(result, {'total': 3, 'finished': 1, 'not_found': 1, 'remaining': payers[2:],
                                  'error': None, 'message': information.MANUAL})
        self.assertEqual(progress.call_args_list, [call(1, 3, 'Pierwszy'), call(2, 3, 'Drugi'), call(3, 3, 'Trzeci')])
        self.assertEqual(select.call_args_list, [call(self.main, payer, engine, open_sent_sets=False) for payer in payers])
        self.assertEqual(read.call_args_list, [call(self.main, EXE, close_result=True, notice=None, stop=None)] * 2)

    def test_batch_excludes_completed_report_even_when_closing_fails(self):
        payers = [{'symbol': name, 'nip': '1234567890'} for name in ('Pierwszy', 'Drugi')]
        self.windows.return_value = [self.main]
        with patch.object(information, 'menu_ocr', return_value=nullcontext(Mock())), \
             patch.object(information, 'select_company') as select, \
             patch.object(information, '_download_for_current',
                          return_value=information._UpdateOutcome('Zamknij raport.', report_reached=True)):
            result = information.download_all_information(payers)

        self.assertEqual((result['finished'], result['remaining'], result['message']), (1, payers[1:], 'Zamknij raport.'))
        select.assert_called_once()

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

        self.assertEqual((result['finished'], result['remaining'], result['error']), (1, payers[1:], None))
        self.assertIn('Przerwano', result['message'])
        select.assert_called_once()

    def test_batch_retains_progress_on_an_unexpected_desktop_exception(self):
        payers = [{'symbol': name, 'nip': '1234567890'} for name in ('Pierwszy', 'Drugi')]
        self.windows.return_value = [self.main]
        with patch.object(information, 'menu_ocr', return_value=nullcontext(Mock())), \
             patch.object(information, 'select_company', side_effect=[None, RuntimeError('UIA fixture error')]), \
             patch.object(information, '_download_for_current', return_value=information._UpdateOutcome('raport', True, True)):
            result = information.download_all_information(payers)

        self.assertEqual((result['finished'], result['remaining']), (1, payers[1:]))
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

        outcome = information._download_for_current(self.main, EXE, close_result=True, notice=notice)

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

        outcome = information._download_for_current(self.main, EXE, close_result=True, stop=stop,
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
