"""Synthetic wizard state tests. CI does not send declarations."""
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, call, patch

from app.integrations.platnik import gui_diagnostic_capture, gui_filing as filing, gui_menu_text, gui_pin
from app.integrations.platnik import gui_company_receipts, gui_desktop
from app.integrations.platnik.gui_company_receipts import column_rows
from app.integrations.platnik.gui_evidence import ReadError


GROUP_SEND = 'Kreator grupowego wysyłania zestawów do ZUS'
GROUP_RECEIPT = 'Kreator grupowego potwierdzania zestawów'
EXE = Path('p2.exe')
PID = 91


def window(title='', *, classname='TfKreatorWysylki', handle=1, enabled=True):
    control = Mock(handle=handle, element_info=SimpleNamespace(class_name=classname))
    control.window_text.return_value = title
    control.is_enabled.return_value = enabled
    control.process_id.return_value = PID
    return control


class FilingTests(TestCase):
    def test_disabled_popup_text_visible_through_parent_can_be_read_but_not_clicked(self):
        text = window(classname='TRichEdit', handle=11, enabled=False)
        api = SimpleNamespace(WindowFromPoint=Mock(return_value=10), IsWindowEnabled=Mock(return_value=False),
                              IsChild=lambda parent, child: (parent, child) == (10, 11))
        with patch.dict('sys.modules', {'win32gui': api}):
            self.assertTrue(gui_menu_text.control_has_point(text, (15, 20), for_read=True))
            self.assertFalse(gui_menu_text.control_has_point(text, (15, 20)))
            api.WindowFromPoint.return_value = 22
            self.assertFalse(gui_menu_text.control_has_point(text, (15, 20), for_read=True))

    def test_main_window_controls_lose_input_when_a_modal_takes_foreground(self):
        roots = {11: 10, 22: 20}
        api = SimpleNamespace(GetForegroundWindow=lambda: 20, GetAncestor=lambda handle, _: roots[handle],
                              IsWindowEnabled=lambda _: True)
        with patch.dict('sys.modules', {'win32gui': api}):
            self.assertFalse(gui_menu_text.foreground_owns_control(11))
            self.assertTrue(gui_menu_text.foreground_owns_control(22))

    def test_read_actions_use_the_open_window_without_a_profile(self):
        executable = Path('/custom-location/p2.exe')
        main = window(classname=filing.MAIN_WINDOW_CLASS)
        unrelated = window(classname='OtherWindow')
        desktop = Mock()
        desktop.return_value.windows.return_value = [unrelated, main]
        with patch.dict('sys.modules', {'pywinauto': SimpleNamespace(Desktop=desktop)}), \
             patch.object(gui_diagnostic_capture, 'interactive_desktop', return_value=True), \
             patch.object(gui_diagnostic_capture, 'process_image', return_value=executable) as image, \
             patch('app.integrations.platnik.gui_agent.load_config') as load_profile:
            config = filing.filing_config(open_only=True)
        self.assertEqual(config, {'executable': executable, 'backend': 'win32',
                                  'window': {'class_name': filing.MAIN_WINDOW_CLASS}, 'running_only': True})
        image.assert_called_once_with(PID)
        load_profile.assert_not_called()

    def test_receipt_set_number_is_read_only_from_the_number_column(self):
        lines = [
            [('Numer', (100, 202, 28, 10)), ('Nazwa', (154, 202, 25, 10))],
            [('22', (108, 219, 14, 10)), ('123', (154, 219, 12, 10))],
            [('123', (108, 238, 21, 10)), ('Dokumenty', (154, 238, 43, 10))],
        ]
        self.assertEqual(column_rows(lines, {'numer'}, 200), [('22', (115, 224)), ('123', (118, 243))])

    def test_ocr_matches_the_group_receipt_command_and_rejects_send(self):
        lines = [
            [('Wyslij', (5, 2, 20, 8)), ('za', (27, 2, 6, 8)),
             ('wielu', (36, 2, 10, 8)), ('platnikow', (48, 2, 24, 8))],
            [('Pobierz', (5, 12, 20, 8)), ('za', (27, 12, 6, 8)),
             ('wielu', (36, 12, 10, 8)), ('platnikow', (48, 12, 24, 8))],
        ]
        self.assertEqual(list(gui_menu_text.caption_points(lines, (filing.GROUP_MENU['receipt'],),
                                                          entire_line=True)), [(15, 16)])

    def test_first_click_opens_group_wizard_and_selects_all_sets(self):
        welcome = window(f'{GROUP_SEND} - krok 1 / 10')
        selection = window(f'{GROUP_SEND} - krok 2 / 10')
        next_button = Mock()
        with patch.object(filing, 'filing_config', return_value={'executable': EXE}), \
             patch.object(filing, 'find_wizard', return_value=None), \
             patch.object(filing, 'open_group_wizard') as open_wizard, \
             patch.object(filing, 'wait_for_wizard', side_effect=[(welcome, *filing.identify(welcome)),
                                                                 (selection, *filing.identify(selection))]), \
             patch.object(filing, '_select_all_group_sets', return_value=selection) as select_all, \
             patch.object(filing, 'dialog_button', return_value=next_button), \
             patch.object(filing, 'press_button') as press:
            session, message = filing.start('send')
        self.assertIsNotNone(session)
        self.assertIsNone(message)
        open_wizard.assert_called_once_with({'executable': EXE}, 'send')
        select_all.assert_called_once_with(selection, EXE)
        self.assertEqual(press.call_args_list, [call(welcome, next_button)])

    def test_group_send_selects_all_with_verified_picker_buttons(self):
        selection = window(f'{GROUP_SEND} - krok 2 / 10')
        picker = window(classname=filing.SET_PICKER_CLASS, handle=2)
        choose, select_all, ok, next_button = (Mock(), Mock(), Mock(), Mock())
        with patch.object(filing, 'process_image', return_value=EXE), \
             patch.object(filing, '_set_picker', return_value=None), \
             patch.object(filing, '_wait_for_set_picker', return_value=picker) as wait_picker, \
             patch.object(filing, '_wait_for_picker_ok', return_value=(picker, ok)) as wait_ok, \
             patch.object(filing, '_wait_for_picker_closed') as wait_closed, \
             patch.object(filing, 'wait_for_wizard',
                          return_value=(selection, *filing.identify(selection))), \
             patch.object(filing, 'dialog_button', side_effect=[choose, select_all, next_button]) as find, \
             patch.object(filing, 'press_button') as press:
            selected = filing._select_all_group_sets(selection, EXE)

        self.assertIs(selected, selection)
        wait_picker.assert_called_once_with(PID, EXE)
        wait_ok.assert_called_once_with(picker, EXE)
        wait_closed.assert_called_once_with(picker, EXE)
        self.assertEqual(find.call_args_list, [
            call(selection, 'Wybierz zestawy', 'Wybierz zestawy...'),
            call(picker, 'Zaznacz wszystkie'),
            call(selection, *filing.NEXT),
        ])
        self.assertEqual(press.call_args_list, [
            call(selection, choose), call(picker, select_all), call(picker, ok),
        ])

    def test_group_send_stops_if_select_all_does_not_enable_ok(self):
        selection = window(f'{GROUP_SEND} - krok 2 / 10')
        picker = window(classname=filing.SET_PICKER_CLASS, handle=2)
        choose, select_all = Mock(), Mock()
        with patch.object(filing, 'process_image', return_value=EXE), \
             patch.object(filing, '_set_picker', return_value=None), \
             patch.object(filing, '_wait_for_set_picker', return_value=picker), \
             patch.object(filing, '_wait_for_picker_ok', side_effect=ReadError('ScreenUnavailable')), \
             patch.object(filing, 'dialog_button', side_effect=[choose, select_all]), \
             patch.object(filing, 'press_button') as press, \
             self.assertRaises(ReadError):
            filing._select_all_group_sets(selection, EXE)
        self.assertEqual(press.call_args_list, [call(selection, choose), call(picker, select_all)])

    def test_second_click_resumes_the_operator_selected_group(self):
        selection = window(f'{GROUP_RECEIPT} - krok 2 / 6')
        with patch.object(filing, 'filing_config', return_value={'executable': EXE}), \
             patch.object(filing, 'find_wizard', return_value=(selection, *filing.identify(selection))), \
             patch.object(filing, 'dialog_button', return_value=Mock()), \
             patch.object(filing, '_select_all_group_sets', return_value=selection) as select_all, \
             patch.object(filing, 'open_group_wizard') as open_wizard:
            session, message = filing.start('receipt')
        open_wizard.assert_not_called()
        select_all.assert_called_once_with(selection, EXE)
        self.assertIsNone(message)
        self.assertEqual((session.handle, session.step, session.wizard.mode), (1, 2, 'receipt'))

    def test_selected_group_send_advances_once_and_uses_the_confirmed_signing_report(self):
        set_selection = window(f'{GROUP_SEND} - krok 2 / 10')
        signing = window(f'{GROUP_SEND} - krok 8 / 10')
        complete = window(f'{GROUP_SEND} - krok 10 / 10')
        plan, step = filing.identify(set_selection)
        session = filing.FilingSession(EXE, PID, 1, plan, step)
        button = Mock()
        with patch.object(filing, 'process_image', return_value=EXE), \
             patch.object(filing, 'desktop_windows',
                          side_effect=[[set_selection], [set_selection], [signing], [complete], []]), \
             patch.object(filing, 'dialog_button', return_value=button) as find, \
             patch.object(filing, 'press_button') as press, patch.object(filing, 'sleep'):
            self.assertEqual(session.advance(), {'closed': True, 'finished': True})
        self.assertIn(call(signing, 'Raport z podpisywania'), find.call_args_list)
        self.assertEqual(press.call_args_list, [
            call(set_selection, button), call(signing, button), call(complete, button),
        ])

    def test_group_receipts_register_after_download(self):
        selection = window(f'{GROUP_RECEIPT} - krok 2 / 6')
        download = window(f'{GROUP_RECEIPT} - krok 3 / 6')
        register = window(f'{GROUP_RECEIPT} - krok 4 / 6')
        complete = window(f'{GROUP_RECEIPT} - krok 6 / 6')
        plan, step = filing.identify(selection)
        session = filing.FilingSession(EXE, PID, 1, plan, step)
        button = Mock()
        with patch.object(filing, 'process_image', return_value=EXE), \
             patch.object(filing, 'desktop_windows',
                          side_effect=[[selection], [download], [register], [complete], []]), \
             patch.object(filing, 'dialog_button', return_value=button) as find, \
             patch.object(filing, 'press_button') as press, patch.object(filing, 'sleep'):
            self.assertTrue(session.advance()['finished'])
        self.assertIn(call(register, 'Raport z pobierania'), find.call_args_list)
        self.assertEqual(press.call_args_list, [call(selection, button), call(register, button), call(complete, button)])

    def test_pin_is_used_once_per_signing_step_and_never_for_other_prompts(self):
        plan = filing.WIZARDS[GROUP_SEND.casefold()]
        session = filing.FilingSession(EXE, PID, 1, plan, 7)
        pin_dialog = window(classname='TFrmDlgNPin', handle=2)
        error_dialog = window(classname='#32770', handle=3)
        menu_popup = window(classname='#32768', handle=4)
        with patch.object(filing, 'read_pin', return_value='test-only') as read, \
             patch.object(filing, 'submit_pin') as enter:
            self.assertIsNone(session._modal([pin_dialog, menu_popup]))
            self.assertIn('ponownie', session._modal([pin_dialog]))
            self.assertIn('#32770', session._modal([error_dialog]))
            session.step = 8
            self.assertIn('komunikat', session._modal([pin_dialog]))
        read.assert_called_once_with()
        enter.assert_called_once_with(pin_dialog, 'test-only')

    def test_external_pin_uses_only_the_configured_driver_and_submits_once(self):
        plan = filing.WIZARDS[GROUP_SEND.casefold()]
        signing = window(f'{GROUP_SEND} - krok 7 / 10', enabled=False)
        internal = window(classname='TFrmDlgNPin', handle=3)
        foreign = window('PIN certyfikatu', classname='#32770', handle=2)
        foreign.process_id.return_value = PID + 1
        driver_exe = Path('driver.exe')
        profile = {'executable': driver_exe, 'title': 'PIN certyfikatu', 'class_name': '#32770', 'button': 'OK'}
        field = window(classname='Edit', handle=4)
        field.style.return_value = 0x20
        button = window('OK', classname='Button', handle=5)
        foreign.descendants.return_value = [field, button]
        with patch.object(filing, 'desktop_windows', side_effect=[
            [signing], [signing, internal], [signing, foreign], [signing, foreign], [],
        ]), patch.object(filing, 'process_image', side_effect=lambda pid: EXE if pid == PID else driver_exe), \
             patch.object(filing, 'owned_by', return_value=True) as owned, \
             patch.object(filing, 'interactive_desktop', return_value=True), patch.object(filing, 'sleep'), \
             patch.object(filing, 'read_pin', return_value='test-only') as read, \
             patch.object(filing, 'submit_pin') as submit, patch.object(filing, 'write_pin_field') as write, \
             patch.object(filing, 'press_button') as press:
            tracker = filing.CertificateDriverPin(profile, PID)
            session = filing.FilingSession(EXE, PID, 1, plan, 7, driver_pin=tracker)
            self.assertTrue(session.advance()['closed'])
            self.assertEqual(read.call_count, 2)
            submit.assert_called_once_with(internal, 'test-only')
            write.assert_called_once_with(field, 'test-only')
            press.assert_called_once_with(foreign, button)
            owned.assert_called_with(foreign.handle, signing.handle, PID)

    def test_external_pin_ignores_lookalikes_and_leaves_existing_prompts_for_operator(self):
        driver_exe = Path('driver.exe')
        profile = {'executable': driver_exe, 'title': 'PIN certyfikatu', 'class_name': '#32770', 'button': 'OK'}
        existing = window('PIN certyfikatu', classname='#32770', handle=2)
        existing.process_id.return_value = PID + 1
        unrelated = window('PIN certyfikatu', classname='#32770', handle=3)
        unrelated.process_id.return_value = PID + 2
        with patch.object(filing, 'desktop_windows', return_value=[existing]), \
             patch.object(filing, 'process_image', side_effect=lambda pid: driver_exe if pid == PID + 1 else EXE), \
             patch.object(filing, 'read_pin') as read:
            tracker = filing.CertificateDriverPin(profile, PID)
            self.assertIsNone(tracker.advance([unrelated]))
            self.assertIn('Sprawdź otwarte okna', tracker.advance([existing]))
            read.assert_not_called()

    def test_external_pin_requires_an_owner_chain_to_the_current_payer_window(self):
        driver_exe = Path('driver.exe')
        profile = {'executable': driver_exe, 'title': 'PIN certyfikatu', 'class_name': '#32770', 'button': 'OK'}
        driver = window('PIN certyfikatu', classname='#32770', handle=2)
        driver.process_id.return_value = PID + 1
        with patch.object(filing, 'desktop_windows', return_value=[]), \
             patch.object(filing, 'process_image', return_value=driver_exe), \
             patch.object(filing, 'owned_by', return_value=False), patch.object(filing, 'read_pin') as read:
            tracker = filing.CertificateDriverPin(profile, PID)
            self.assertIn('wpisz PIN ręcznie', tracker.advance([driver], owner_handle=1))
            read.assert_not_called()
            driver.descendants.assert_not_called()

    def test_cannot_start_at_the_final_send_step(self):
        wizard = window(f'{GROUP_SEND} - krok 8 / 10')
        with patch('app.integrations.platnik.gui_agent.default_profile', return_value=Mock(is_file=lambda: False)), \
             patch.object(filing, 'discover_executable', return_value=EXE), \
             patch.object(filing, 'desktop_windows', return_value=[wizard]), \
             patch.object(filing, 'process_image', return_value=EXE), \
             self.assertRaisesRegex(ValueError, 'wybierz zestawy'):
            filing.start('send')

    def test_inline_pin_is_written_once_in_the_certificate_step(self):
        plan = filing.WIZARDS[GROUP_SEND.casefold()]
        session = filing.FilingSession(EXE, PID, 1, plan, 6)
        wizard = window(f'{GROUP_SEND} - krok 6 / 10')
        password = Mock()
        with patch.object(filing, 'pin_fields', return_value=[password]), \
             patch.object(filing, 'dialog_button', return_value=Mock()) as find, \
             patch.object(filing, 'read_pin', return_value='test-only') as read, \
             patch.object(filing, 'write_pin_field') as fill:
            self.assertIsNone(session._inline_pin(wizard))
            self.assertIn('Sprawdź certyfikat', session._inline_pin(wizard))
        find.assert_called_once_with(wizard, 'Wyświetl certyfikat')
        read.assert_called_once_with()
        fill.assert_called_once_with(password, 'test-only')

    def test_pin_uses_its_own_windows_credential(self):
        with patch.object(gui_pin.credential_store, 'save_named', return_value=True) as save, \
             patch.object(gui_pin.credential_store, 'delete_named') as delete, \
             patch.object(gui_pin.credential_store, 'read_named', side_effect=['test-only', None]) as read:
            gui_pin.save_pin('test-only')
            self.assertEqual(gui_pin.read_pin(), 'test-only')
            gui_pin.forget_pin()
        save.assert_called_once_with(gui_pin.PIN_TARGET, 'test-only', 'Płatnik certificate PIN')
        delete.assert_called_once_with(gui_pin.PIN_TARGET)
        self.assertEqual(read.call_args_list, [call(gui_pin.PIN_TARGET), call(gui_pin.PIN_TARGET)])


class SingleReceiptTests(TestCase):
    def test_registry_foreground_activation_uses_the_top_level_handle(self):
        receipts = gui_company_receipts
        picker = window(classname=receipts.PAYER_PICKER_CLASS, handle=2)
        api = SimpleNamespace(IsIconic=lambda _: False, SetForegroundWindow=Mock())
        with (patch.dict('sys.modules', {'win32gui': api, 'win32con': SimpleNamespace(SW_RESTORE=9),
                                        'pywintypes': SimpleNamespace(error=OSError)}),
              patch.object(receipts, 'foreground_owns_control', side_effect=[False, True])):
            receipts._focus_window(picker)
        api.SetForegroundWindow.assert_called_once_with(2)
        picker.set_focus.assert_not_called()

    def test_find_row_reads_visible_registry_page_before_trying_to_scroll(self):
        receipts = gui_company_receipts
        grid = window(classname='TdxDBGrid')
        grid.rectangle.return_value.top = 200
        lines = [[('Symbol', (105, 202, 40, 12)), ('Nazwisko', (265, 202, 50, 12))],
                 [('Klient', (105, 220, 30, 12)), ('Testowy', (145, 220, 50, 12))]]
        with patch.object(receipts, 'read_control', return_value=lines), patch.object(receipts, '_key') as keys:
            self.assertEqual(receipts._find_row(grid, {'symbol'}, 'Klient Testowy', Mock()), (120, 226))
        keys.assert_not_called()

    def test_find_row_allows_page_down_to_move_selection_before_scrolling(self):
        receipts = gui_company_receipts
        grid = window(classname='TdxDBGrid')
        first_page = [('inny płatnik', (25, 50))]
        last_page = [('szukany płatnik', (25, 70))]
        page_downs = 0

        def navigate(_grid, keys, **_):
            nonlocal page_downs
            if keys == '{PGDN}':
                page_downs += 1

        with (patch.object(receipts, 'column_rows', side_effect=lambda *_: last_page if page_downs > 1 else first_page),
              patch.object(receipts, 'read_control'), patch.object(receipts, 'sleep'),
              patch.object(receipts, '_key', side_effect=navigate)):
            self.assertEqual(receipts._find_row(grid, {'symbol'}, 'Szukany płatnik', Mock()), (25, 70))
        self.assertEqual(page_downs, 2)

    def test_grid_shortcut_clicks_a_live_row_to_get_keyboard_focus_without_set_focus(self):
        receipts = gui_company_receipts
        grid = window(classname='TdxDBGrid')
        send = Mock()
        with (patch.dict('sys.modules', {'pywinauto.keyboard': SimpleNamespace(send_keys=send)}),
              patch.object(receipts, 'foreground_owns_control', return_value=True),
              patch.object(receipts, 'keyboard_focus_within', side_effect=[False, True, True]),
              patch.object(receipts, 'click_on_control') as click):
            receipts._key(grid, '{PGDN}', focus_point=(40, 60))
        click.assert_called_once_with(grid, (40, 60))
        send.assert_called_once_with('{PGDN}')
        grid.set_focus.assert_not_called()

    def test_registry_nip_uses_the_left_identity_field_on_the_first_row(self):
        receipts = gui_company_receipts
        grid = window(classname='TdxDBGrid')
        grid.rectangle.return_value = SimpleNamespace(left=10, right=290, bottom=110)
        picker = window(classname=receipts.PAYER_PICKER_CLASS)
        nip, regon, document = [window(classname='TdxDBEdit') for _ in range(3)]
        for field, rect in zip((nip, regon, document), [(30, 140, 90, 150), (150, 140, 210, 150), (150, 160, 210, 170)]):
            field.rectangle.return_value = SimpleNamespace(**dict(zip(('left', 'top', 'right', 'bottom'), rect)))
        picker.descendants.side_effect = lambda class_name: [document, regon, nip] if class_name == 'TdxDBEdit' else []
        field = receipts._nip_field(picker, grid)
        self.assertIs(field, nip)
        with (patch.object(receipts, 'read_native_text', return_value='') as native,
              patch.object(receipts, 'read_control', return_value=[[('1234567890', (0, 0, 10, 10))]]) as read):
            engine = Mock()
            self.assertTrue(receipts._selected_nip(field, '1234567890', engine))
        native.assert_called_once_with(nip)
        read.assert_called_once_with(nip, engine, numeric=True)

    def test_highlighted_row_fallback_requires_a_unique_selection_band(self):
        grid = window(classname='TdxDBGrid')
        api = SimpleNamespace(IsWindowVisible=lambda _: True, GetWindowRect=lambda _: (10, 20, 210, 80))
        selected = set(range(20, 32))

        class Pixels:
            def __getitem__(self, point):
                return (0, 120, 215) if point[1] in selected else (244, 241, 220)

        class Capture:
            height = 60
            load = staticmethod(Pixels)

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

        with (patch.dict('sys.modules', {'win32gui': api, 'win32con': SimpleNamespace(COLOR_HIGHLIGHT=13),
                                        'win32api': SimpleNamespace(GetSysColor=lambda _: 0xD77800),
                                        'PIL': SimpleNamespace(ImageGrab=SimpleNamespace(grab=lambda **_: Capture()))}),
              patch.object(gui_menu_text, 'foreground_owns_control', return_value=True),
              patch.object(gui_menu_text, 'control_has_point', return_value=True)):
            self.assertEqual(gui_menu_text.selected_row_point(grid), (35, 46))
            selected.update(range(40, 50))
            self.assertIsNone(gui_menu_text.selected_row_point(grid))

    def test_switch_payer_reads_moved_grid_row_before_double_click(self):
        picker = window(classname='TfWybierzPlatnika', handle=2)
        picker.descendants.return_value = []
        grid = window(classname='TdxDBGrid', handle=3)
        payer = {'symbol': 'Klient', 'nip': '1234567890'}
        receipts = gui_company_receipts
        with (patch.dict('sys.modules', {'pywinauto.win32defines': SimpleNamespace(WM_CLOSE=0x10)}),
              patch.object(receipts, '_key'), patch.object(receipts, '_focus_window'),
              patch.object(receipts, '_wait', side_effect=[picker, True, True, True]),
              patch.object(receipts, '_window', return_value=picker),
              patch.object(receipts, '_grid', return_value=grid),
              patch.object(receipts, '_nip_field'), patch.object(receipts, 'selected_row_point', return_value=None),
              patch.object(receipts, '_find_row', return_value=(25, 50)),
              patch.object(receipts, 'column_rows', return_value=[('klient', (25, 75))]),
              patch.object(receipts, 'read_control'), patch.object(receipts, '_selected_nip', side_effect=[False, True]),
              patch.object(receipts, 'click_on_control') as click):
            receipts.select_company(window(classname=filing.MAIN_WINDOW_CLASS), payer, Mock(), open_sent_sets=False)
        self.assertEqual(click.call_args_list, [call(grid, (25, 50)), call(grid, (25, 75), double=True)])

    def test_selected_payer_uses_the_toolbar_before_checking_for_correction_notice(self):
        receipts = gui_company_receipts
        main = window(classname=filing.MAIN_WINDOW_CLASS)
        picker = window(classname=receipts.PAYER_PICKER_CLASS, handle=2)
        toolbar = window(classname='TdxBarControl', handle=3)
        grid = window(classname='TdxDBGrid', handle=4)
        payer = {'symbol': 'Klient', 'nip': '1234567890'}
        picker.descendants.return_value = [toolbar]
        lines = [[('Wybierz', (20, 10, 30, 12)), ('do', (54, 10, 9, 12)), ('kontekstu', (67, 10, 40, 12))]]

        for switches in (True, False):
            with self.subTest(switches=switches):
                submitted = False
                main.window_text.side_effect = lambda: 'Płatnik - Klient' if submitted else 'Płatnik - Inny'

                def active_window(_pid, classname):
                    if classname == receipts.PAYER_PICKER_CLASS:
                        return None if submitted else picker
                    self.assertTrue(submitted, 'The agent checked for corrections with the registry still open')
                    return None

                def click_toolbar(control, point, *, double):
                    nonlocal submitted
                    self.assertEqual((control, point, double), (toolbar, (35, 16), False))
                    submitted = switches

                def wait_once(check, detail, **_):
                    if value := check():
                        return value
                    raise ReadError('ScreenUnavailable', detail=detail)

                with (patch.dict('sys.modules', {'pywinauto.win32defines': SimpleNamespace(WM_CLOSE=0x10)}),
                      patch.object(receipts, '_focus_window'),
                      patch.object(receipts, '_key') as shortcut,
                      patch.object(receipts, '_window', side_effect=active_window),
                      patch.object(receipts, '_wait', side_effect=wait_once),
                      patch.object(receipts, '_grid', return_value=grid),
                      patch.object(receipts, '_nip_field'),
                      patch.object(receipts, '_find_row') as find,
                      patch.object(receipts, '_selected_nip', return_value=True),
                      patch.object(receipts, 'read_control', return_value=lines),
                      patch.object(receipts, 'click_on_control', side_effect=click_toolbar) as click):
                    if switches:
                        receipts.select_company(main, payer, Mock(), open_sent_sets=False, picker=picker)
                    else:
                        with self.assertRaises(ReadError) as error:
                            receipts.select_company(main, payer, Mock(), open_sent_sets=False, picker=picker)
                        self.assertIn('Rejestr płatników pozostał otwarty', error.exception.detail)
                shortcut.assert_not_called()
                find.assert_not_called()
                click.assert_called_once()

    def test_already_active_payer_closes_registry_after_matching_the_nip(self):
        receipts = gui_company_receipts
        main = window('Płatnik - Klient', classname=filing.MAIN_WINDOW_CLASS)
        picker = window(classname=receipts.PAYER_PICKER_CLASS, handle=2)
        payer = {'symbol': 'Klient', 'nip': '1234567890'}
        with (patch.dict('sys.modules', {'pywinauto.win32defines': SimpleNamespace(WM_CLOSE=0x10)}),
              patch.object(receipts, '_focus_window'), patch.object(receipts, '_wait', side_effect=[True, True]),
              patch.object(receipts, '_window', return_value=picker),
              patch.object(receipts, '_grid', return_value=window(classname='TdxDBGrid', handle=3)),
              patch.object(receipts, '_nip_field', return_value=Mock()),
              patch.object(receipts, '_selected_nip', return_value=True),
              patch.object(receipts, '_activate_payer') as activate):
            receipts.select_company(main, payer, Mock(), open_sent_sets=False, picker=picker)
        picker.post_message.assert_called_once_with(0x10)
        activate.assert_not_called()

    def test_already_active_payer_closes_registry_even_after_selecting_a_different_row(self):
        receipts = gui_company_receipts
        main = window('Płatnik - Klient', classname=filing.MAIN_WINDOW_CLASS)
        picker = window(classname=receipts.PAYER_PICKER_CLASS, handle=2)
        grid = window(classname='TdxDBGrid', handle=3)
        field = Mock()
        payer = {'symbol': 'Klient', 'nip': '1234567890'}
        with (patch.dict('sys.modules', {'pywinauto.win32defines': SimpleNamespace(WM_CLOSE=0x10)}),
              patch.object(receipts, '_focus_window'), patch.object(receipts, '_wait', return_value=True),
              patch.object(receipts, '_window', return_value=picker),
              patch.object(receipts, '_grid', return_value=grid), patch.object(receipts, '_nip_field', return_value=field),
              patch.object(receipts, '_find_row', return_value=(25, 50)),
              patch.object(receipts, 'click_on_control') as click,
              patch.object(receipts, '_selected_nip', side_effect=[False, True]),
              patch.object(receipts, '_activate_payer') as activate):
            receipts.select_company(main, payer, Mock(), open_sent_sets=False, picker=picker)
        click.assert_called_once_with(grid, (25, 50))
        picker.post_message.assert_called_once_with(0x10)
        activate.assert_not_called()

    def test_company_context_acknowledges_expected_notice_before_accepting_main_window(self):
        main = window('Płatnik - Test payer', classname=filing.MAIN_WINDOW_CLASS)
        notice = window('Informacja', classname='TfKomunikatBox')
        rich_text = Mock()
        notice.descendants.return_value = [rich_text]
        ok = Mock()
        engine = Mock()
        ocr_lines = [[('Zbliza sie koniec terminu na zlozenie dokumentow korygujacych za okres rozliczeniowy 2022-05',
                       (0, 0, 10, 10))]]
        with patch.object(gui_company_receipts, '_window', return_value=notice), \
             patch.object(gui_company_receipts, 'read_control', return_value=ocr_lines), \
             patch.object(gui_company_receipts, 'dialog_button', return_value=ok) as find_button, \
             patch.object(gui_company_receipts, 'press_button') as press:
            self.assertFalse(gui_company_receipts._context_loaded(main, 'Test payer', engine))
        find_button.assert_called_once_with(notice, 'OK')
        press.assert_called_once_with(notice, ok)

    def test_company_context_does_not_ignore_unrecognized_information_dialog(self):
        main = window('Płatnik - Test payer', classname=filing.MAIN_WINDOW_CLASS)
        notice = window('Informacja', classname='TfKomunikatBox')
        notice.descendants.return_value = [Mock()]
        with patch.object(gui_company_receipts, '_window', return_value=notice), \
             patch.object(gui_company_receipts, 'read_control', return_value=[[('Inny komunikat', (0, 0, 10, 10))]]), \
             patch.object(gui_company_receipts, 'dialog_button') as find_button:
            self.assertFalse(gui_company_receipts._context_loaded(main, 'Test payer', Mock()))
        find_button.assert_not_called()

    def test_old_period_correction_notice_uses_native_text(self):
        notice = window('Informacja', classname='TfKomunikatBox')
        rich_text = Mock()
        rich_text.window_text.return_value = (
            'Nie można korygować dokumentów rozliczeniowych za okresy do grudnia 2021 r.'
        )
        notice.descendants.return_value = [rich_text]
        ok = Mock()
        with patch.object(gui_company_receipts, 'read_control') as ocr, \
             patch.object(gui_company_receipts, 'dialog_button', return_value=ok), \
             patch.object(gui_company_receipts, 'press_button') as press:
            self.assertTrue(gui_company_receipts.acknowledge_correction_deadline_notice(notice, Mock()))
        ocr.assert_not_called()
        press.assert_called_once_with(notice, ok)

    def test_company_context_resumes_if_operator_closes_notice_between_reads(self):
        main = window('Płatnik - Test payer', classname=filing.MAIN_WINDOW_CLASS)
        notice = window('Informacja', classname='TfKomunikatBox', handle=51)
        attempts = {}
        engine = Mock()
        with patch.object(gui_company_receipts, '_window', side_effect=[notice, None, None]), \
             patch.object(gui_company_receipts, 'acknowledge_correction_deadline_notice',
                          side_effect=RuntimeError('window closed')) as acknowledge:
            self.assertFalse(gui_company_receipts._context_loaded(main, 'Test payer', engine, notice_attempts=attempts))
            self.assertTrue(gui_company_receipts._context_loaded(main, 'Test payer', engine, notice_attempts=attempts))
        acknowledge.assert_called_once_with(notice, engine)

    def test_company_context_retries_notice_when_controls_render_late(self):
        main = window('Płatnik - Test payer', classname=filing.MAIN_WINDOW_CLASS)
        notice = window('Informacja', classname='TfKomunikatBox', handle=51)
        attempts, engine = {}, Mock()
        with patch.object(gui_company_receipts, '_window', side_effect=[notice, notice, notice, None]), \
             patch.object(gui_company_receipts, 'monotonic', side_effect=[0, 0.5, 1]), \
             patch.object(gui_company_receipts, 'acknowledge_correction_deadline_notice',
                          side_effect=[False, True]) as acknowledge:
            for _ in range(3):
                self.assertFalse(gui_company_receipts._context_loaded(main, 'Test payer', engine, notice_attempts=attempts))
            self.assertTrue(gui_company_receipts._context_loaded(main, 'Test payer', engine, notice_attempts=attempts))
        self.assertEqual(acknowledge.call_count, 2)

    def test_receipt_wait_accepts_final_step_only_on_expected_window(self):
        wrapper = window('Kreator potwierdzania zestawów — krok 5/5', handle=51)
        app = Mock()
        app.window.return_value.wrapper_object.return_value = wrapper
        with patch.object(gui_desktop, 'interactive_desktop', return_value=True):
            self.assertEqual(gui_desktop.wait_for_confirmation_step(app, '[35]', expected_handle=51), (wrapper, 5))
            with self.assertRaises(ReadError):
                gui_desktop.wait_for_confirmation_step(app, '[35]', expected_handle=52)
        self.assertEqual(app.window.call_args.kwargs['class_name'], 'TfKreatorWysylki')

    def test_receipt_can_reach_final_step_without_stopping_at_three(self):
        details = window('Zestaw dokumentów nr 17', classname='TfZestaw', handle=11)
        wizard = window('Kreator potwierdzania zestawów - krok 1/5', handle=22)
        plan = filing.WIZARDS['kreator potwierdzania zestawów']
        pywinauto = SimpleNamespace(Application=Mock())
        timings = SimpleNamespace(TimeoutError=TimeoutError)
        with patch.dict('sys.modules', {'pywinauto': pywinauto, 'pywinauto.timings': timings}), \
             patch.object(gui_company_receipts, 'process_image', return_value=EXE), \
             patch.object(gui_company_receipts, 'find_wizard', return_value=None), \
             patch.object(gui_company_receipts, '_open_receipt_menu') as open_menu, \
             patch.object(gui_company_receipts, '_wait', side_effect=[(wizard, plan, 1), True]), \
             patch.object(gui_company_receipts, 'wait_for_confirmation_step', return_value=(wizard, 5)), \
             patch.object(gui_company_receipts, 'advance_wizard') as advance:
            self.assertTrue(gui_company_receipts._download_receipt(details, EXE))
        open_menu.assert_called_once_with(details)
        self.assertEqual([request.args[1] for request in advance.call_args_list], [1, 5])
        self.assertEqual(advance.call_args.kwargs['message'], 'potwierdzenie zostało zarejestrowane')
        self.assertTrue(all(request.kwargs['expected_handle'] == wizard.handle for request in advance.call_args_list))

    def test_open_set_action_requires_one_verified_numbered_set(self):
        details = window('Zestaw dokumentów nr 17', classname='TfZestaw', handle=11)
        timings = SimpleNamespace(TimeoutError=TimeoutError)
        with patch.dict('sys.modules', {'pywinauto.timings': timings}), \
             patch.object(gui_company_receipts, 'filing_config', return_value={'executable': EXE}), \
             patch.object(gui_company_receipts, 'process_image', return_value=EXE), \
             patch.object(gui_company_receipts, 'desktop_windows', return_value=[details]), \
             patch.object(gui_company_receipts, '_download_receipt', return_value=False) as read:
            self.assertEqual(gui_company_receipts.download_open_set_receipt(), {'set_number': 17, 'registered': False})
            details.window_text.return_value = 'Inny dokument'
            with self.assertRaises(ReadError):
                gui_company_receipts.download_open_set_receipt()
        read.assert_called_once_with(details, EXE)
        details.post_message.assert_not_called()
