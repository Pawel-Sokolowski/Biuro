"""Select a verified inbox file in the native Płatnik import wizard."""
import re

from app.integrations.platnik.gui_company_receipts import _wait, payer_title_matches
from app.integrations.platnik.gui_desktop import dialog_button, interactive_desktop, menu_label, process_image, read_native_text
from app.integrations.platnik.gui_diagnostic_capture import discover_executable
from app.integrations.platnik.gui_evidence import ReadError
from app.integrations.platnik.gui_filing import MAIN_WINDOW_CLASS, NEXT, automation, desktop_windows, owned_by, press_button


IMPORT_WIZARD_CLASS = 'tfkreatorkedua'
FILE_STEP = re.compile(r'\bkrok\s*3\s*/\s*6\s*$', re.IGNORECASE)
FILE_EDIT_ID = 1148
OPEN_ID = 1
BM_CLICK = 0x00F5


def _is_file_step(window):
    return (window.element_info.class_name.casefold() == IMPORT_WIZARD_CLASS
            and FILE_STEP.search(window.window_text()) is not None)


def _native_control(dialog, class_name, native_id):
    controls = [control for control in dialog.descendants(class_name=class_name)
                if control.control_id() == native_id and control.is_visible() and control.is_enabled()]
    if len(controls) != 1:
        raise ReadError('ProfileMismatch', detail='Nie rozpoznano pola nazwy pliku lub przycisku Otwórz.')
    return controls[0]


def select_in_open_wizard(path, symbol):
    """Populate step 3 of the wizard, leaving the decision to start import to the operator."""
    filename = str(path.resolve(strict=True))
    if not interactive_desktop():
        raise ReadError('DesktopUnavailable')
    with automation():
        executable = discover_executable(main_class=MAIN_WINDOW_CLASS)
        main_windows = [window for window in desktop_windows()
                        if window.element_info.class_name.casefold() == MAIN_WINDOW_CLASS.casefold()
                        and process_image(window.process_id()) == executable]
        if len(main_windows) != 1:
            raise ReadError('AppUnavailable', detail='Otwórz jedno okno Płatnika na bieżącym pulpicie.')
        main, = main_windows
        pid = main.process_id()
        if not payer_title_matches(main, symbol):
            raise ReadError('ProfileMismatch', detail='Otwarta kartoteka Płatnika różni się od płatnika w mapowaniu KEDU.')

        def dialogs():
            if process_image(pid) != executable or not payer_title_matches(main, symbol):
                raise ReadError('ProfileMismatch', detail='Płatnik zmienił kontekst podczas wyboru pliku.')
            return [window for window in desktop_windows() if window.process_id() == pid
                    and window.handle != main.handle and window.element_info.class_name != 'TApplication']

        windows = dialogs()
        if len(windows) != 1 or not _is_file_step(windows[0]) or not windows[0].is_enabled():
            raise ReadError('ScreenUnavailable', detail='Otwórz krok 3 z 6 kreatora importu w wybranej kartotece.')
        wizard, = windows
        if dialog_button(wizard, *NEXT) is not None:
            raise ReadError('ProfileMismatch', detail='Kreator ma już pliki. Usuń je przed wyborem zestawu z Biuro.')
        if (browse := dialog_button(wizard, 'Przeglądaj...')) is None:
            raise ReadError('ProfileMismatch', detail='Płatnik nie udostępnił przycisku Przeglądaj.')
        press_button(wizard, browse)

        def file_dialog():
            windows = dialogs()
            if not any(window.handle == wizard.handle and _is_file_step(window) for window in windows):
                raise ReadError('ProfileMismatch', detail='Kreator zmienił krok podczas otwierania pliku KEDU.')
            active = [window for window in windows if window.handle != wizard.handle and window.is_enabled()]
            if not active:
                return None
            if (len(active) != 1 or active[0].element_info.class_name != '#32770'
                    or not owned_by(active[0].handle, wizard.handle, pid)):
                raise ReadError('ProfileMismatch', detail='Płatnik otworzył inne okno niż wybór pliku KEDU.')
            return active[0]

        picker = _wait(file_dialog, 'Płatnik nie otworzył wyboru pliku.')
        field = _native_control(picker, 'Edit', FILE_EDIT_ID)
        accept = _native_control(picker, 'Button', OPEN_ID)
        if menu_label(accept.window_text()) != menu_label('Otwórz'):
            raise ReadError('ProfileMismatch', detail='Nie potwierdzono przycisku Otwórz w wyborze pliku.')
        field.set_edit_text(filename)
        live_picker = file_dialog()
        # WM_GETTEXT can read the Edit control across Płatnik's process boundary.
        if (live_picker is None or live_picker.handle != picker.handle
                or read_native_text(_native_control(live_picker, 'Edit', FILE_EDIT_ID), limit=32768) != filename
                or _native_control(live_picker, 'Button', OPEN_ID).handle != accept.handle):
            raise ReadError('ProfileMismatch', detail='Płatnik nie potwierdził wpisanej ścieżki KEDU.')
        accept.post_message(BM_CLICK)

        def file_selected():
            windows = dialogs()
            return (len(windows) == 1 and windows[0].handle == wizard.handle and _is_file_step(windows[0])
                    and windows[0].is_enabled() and dialog_button(windows[0], *NEXT) is not None)

        _wait(file_selected, 'Płatnik nie potwierdził wyboru pliku. Sprawdź komunikat kreatora.')
