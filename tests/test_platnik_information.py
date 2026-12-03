"""Synthetic Płatnik information updates exercise only documented UI controls."""
from pathlib import Path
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
        self.windows.side_effect = [[self.main], [self.main, popup, shadow, running],
                                    [self.main, running], [self.main, finished]]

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
