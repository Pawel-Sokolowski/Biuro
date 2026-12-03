"""Start the current payer's information update on the local Windows desktop."""
from time import monotonic, sleep

from app.integrations.platnik.gui_desktop import accessible_window, main_window, menu_label, post_menu, process_image
from app.integrations.platnik.gui_evidence import ReadError
from app.integrations.platnik.gui_filing import (
    POPUP_CLASSES, click_accessible, desktop_windows, filing_config, menu_popups, open_accessible_menu, press_button,
)
from app.integrations.platnik.gui_menu_text import click_caption


MENU = 'Administracja'
ACTION = 'Aktualizuj komponenty programu i dane płatnika'
UPDATE_TITLE = 'Aktualizacja programu i danych płatnika'
DOWNLOAD = ('Pobierz aktualizację', 'Pobierz aktualizacje')
REPORT = 'Przebieg aktualizacji'
MANUAL = ('Płatnik oczekuje na obsłużenie komunikatu. Sprawdź otwarte okno i dokończ '
          'pobieranie w Płatniku, jeśli wymaga potwierdzenia, podpisu lub aktualizacji programu.')
POLL_INTERVAL = 0.25


def _update_button(dialog, *captions, enabled=True):
    wanted = {menu_label(caption) for caption in captions}

    def matching(controls):
        return [button for button in controls
                if (button.element_info.class_name in ('TCorelButton', 'TButton', 'Button')
                    or button.element_info.class_name.casefold().startswith('windowsforms10.button.'))
                and button.is_visible() and (not enabled or button.is_enabled())
                and menu_label(button.window_text()) in wanted]

    try:
        controls = accessible_window(dialog).descendants(control_type='Button')
    except Exception:
        controls = []
    buttons = matching(controls) or matching(dialog.descendants())
    if len(buttons) > 1:
        raise ReadError('ProfileMismatch')
    return buttons[0] if buttons else None


def _press_download(dialog, button):
    if (menu_label(dialog.window_text()) != menu_label(UPDATE_TITLE)
            or menu_label(button.window_text()) not in {menu_label(caption) for caption in DOWNLOAD}):
        raise ReadError('ProfileMismatch')
    if button.element_info.class_name in ('TCorelButton', 'TButton', 'Button'):
        press_button(dialog, button)
        return
    import win32gui

    handle = button.handle
    if (not handle or not win32gui.IsChild(dialog.handle, handle)
            or not win32gui.IsWindowVisible(handle) or not win32gui.IsWindowEnabled(handle)):
        raise ReadError('ProfileMismatch')
    click_accessible(dialog, button, child=handle)


def _known_updater(window):
    return (window.element_info.class_name.casefold().startswith('windowsforms10.window.')
            and _update_button(window, 'Zapisz raport', enabled=False) is not None
            and (_update_button(window, 'Przerwij', enabled=False) is not None
                 or _update_button(window, 'Zamknij', enabled=False) is not None))


def _open_update_menu(main):
    try:
        post_menu(main, MENU, ACTION)
        return
    except ReadError as error:
        if error.code == 'DesktopUnavailable':
            raise
    except Exception:
        pass  # Some Płatnik builds use an owner-drawn menu outside the native menu API.
    try:
        if open_accessible_menu(main, ACTION, heading=MENU):
            return
    except ReadError as error:
        if error.code == 'DesktopUnavailable':
            raise
    except Exception:
        pass

    pid = main.process_id()
    popups = menu_popups(pid)
    if not popups:
        main.set_focus()
        toolbars = main.descendants(class_name='TdxBarControl')
        if click_caption(pid, toolbars, (MENU,), entire_line=False):
            deadline = monotonic() + 2
            while not popups and monotonic() < deadline:
                sleep(POLL_INTERVAL)
                popups = menu_popups(pid)
    if not popups or not click_caption(pid, popups, (ACTION,)):
        raise ReadError('ScreenUnavailable', detail=(
            f'Płatnik nie udostępnił polecenia „{ACTION}” w menu {MENU}. Sprawdź aktywny kontekst płatnika.'
        ))


def _process_dialogs(main_handle, pid, executable):
    if process_image(pid) != executable:
        raise ReadError('AppUnavailable')
    return [window for window in desktop_windows() if window.process_id() == pid and window.handle != main_handle
            and window.element_info.class_name not in ('TApplication', 'SysShadow', *POPUP_CLASSES)]


def download_information(*, timeout=90):
    """Click the documented update action and report its observed state."""
    config = filing_config(open_only=True)
    executable = config['executable']
    main = main_window(config).wrapper_object()
    pid = main.process_id()

    def dialogs():
        return _process_dialogs(main.handle, pid, executable)

    if any(dialog.is_enabled() for dialog in dialogs()):
        raise ReadError('ScreenUnavailable', detail='Najpierw zakończ otwarte okno w Płatniku.')
    _open_update_menu(main)
    deadline = monotonic() + 15
    while monotonic() < deadline:
        active = [dialog for dialog in dialogs() if dialog.is_enabled()]
        if len(active) > 1:
            return MANUAL
        if active:
            update = active[0]
            titled = menu_label(update.window_text()) == menu_label(UPDATE_TITLE)
            if titled and (button := _update_button(update, *DOWNLOAD)):
                handle = update.handle
                _press_download(update, button)
                break
            if _known_updater(update):
                # This version starts the update immediately after the menu command.
                handle = update.handle
                break
            if not titled:
                return MANUAL
        sleep(POLL_INTERVAL)
    else:
        raise ReadError('ScreenUnavailable', detail='Płatnik nie udostępnił przycisku „Pobierz aktualizację”.')

    deadline = monotonic() + timeout
    while monotonic() < deadline:
        current = dialogs()
        other = [dialog for dialog in current if dialog.handle != handle and dialog.is_enabled()]
        if other:
            if len(other) != 1 or not _known_updater(other[0]):
                return MANUAL
            handle = other[0].handle
        update = next((dialog for dialog in current if dialog.handle == handle), None)
        if update is None:
            return 'Okno aktualizacji w Płatniku zostało zamknięte lub zmienione. Sprawdź wynik w Dzienniku operacji.'
        titled = menu_label(update.window_text()) == menu_label(UPDATE_TITLE)
        if titled and update.is_enabled() and _update_button(update, REPORT) and _update_button(update, 'Zamknij'):
            return 'Płatnik wyświetlił wynik aktualizacji. Szczegóły są pod przyciskiem „Przebieg aktualizacji”.'
        updater = _known_updater(update)
        if updater and update.is_enabled() and _update_button(update, 'Zamknij'):
            return 'Płatnik wyświetlił wynik aktualizacji. Sprawdź raport w Płatniku.'
        if not (titled or updater):
            return MANUAL
        sleep(POLL_INTERVAL)
    return 'Pobieranie uruchomiono w Płatniku. Aktualizacja nie pokazała wyniku w wyznaczonym czasie.'
