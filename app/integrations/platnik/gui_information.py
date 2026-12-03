"""Update payer information in order on the local Windows desktop."""
from dataclasses import dataclass
import logging
from time import monotonic, sleep

from app.integrations.platnik.gui_company_receipts import RowNotFound, select_company
from app.integrations.platnik.gui_desktop import accessible_window, main_window, menu_label, post_menu, process_image
from app.integrations.platnik.gui_evidence import ERRORS, ReadError
from app.integrations.platnik.gui_filing import (
    POPUP_CLASSES, click_accessible, desktop_windows, filing_config, menu_popups, open_accessible_menu,
    press_button, submit_pin,
)
from app.integrations.platnik.gui_menu_text import click_caption, menu_ocr
from app.integrations.platnik.gui_pin import read_pin


MENU = 'Administracja'
ACTION = 'Aktualizuj komponenty programu i dane płatnika'
UPDATE_TITLE = 'Aktualizacja programu i danych płatnika'
DOWNLOAD = ('Pobierz aktualizację', 'Pobierz aktualizacje')
REPORT = 'Przebieg aktualizacji'
UPDATE_QUESTION = 'Dane płatnika nie są aktualne. Czy chcesz zaktualizować dane?'
REQUEST_CLASS = 'tfrmpobieraniedanychzus'
PIN_CLASS = 'tfrmdlgnpin'
MANUAL = ('Płatnik oczekuje na obsłużenie komunikatu. Sprawdź otwarte okno i dokończ '
          'pobieranie w Płatniku, jeśli wymaga potwierdzenia, podpisu lub aktualizacji programu.')
POLL_INTERVAL = 0.25
OPERATOR_WAIT_SECONDS = 300
INFRASTRUCTURE_WINDOWS = ('TApplication', 'SysShadow', 'Internet Explorer_Hidden', *POPUP_CLASSES)
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _UpdateOutcome:
    message: str
    report_reached: bool = False
    ready_for_next: bool = False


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
    if (not _is_update_dialog(dialog)
            or menu_label(button.window_text()) not in {menu_label(caption) for caption in DOWNLOAD}):
        raise ReadError('ProfileMismatch')
    _press_update_button(dialog, button)


def _press_update_button(dialog, button):
    classname = button.element_info.class_name
    if not dialog.is_enabled():
        raise ReadError('ScreenUnavailable')
    if classname in ('TCorelButton', 'TButton', 'Button'):
        press_button(dialog, button)
        return
    if not classname.casefold().startswith('windowsforms10.button.'):
        raise ReadError('ProfileMismatch')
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


def _is_update_dialog(window):
    return (window.element_info.class_name.casefold() == 'tfaktualizacja'
            or menu_label(window.window_text()) == menu_label(UPDATE_TITLE))


def _confirm_update(dialog):
    if (dialog.element_info.class_name != '#32770' or menu_label(dialog.window_text()) != menu_label('Płatnik')
            or _update_button(dialog, 'Nie') is None):
        return None
    labels = [child.window_text() for child in dialog.descendants(class_name='Static')
              if child.element_info.class_name == 'Static' and child.is_visible()]
    if menu_label(' '.join(labels)) == menu_label(UPDATE_QUESTION):
        return _update_button(dialog, 'Tak')
    return None


def _is_data_request(dialog):
    return (dialog.element_info.class_name.casefold() == REQUEST_CLASS
            and all(_update_button(dialog, caption, enabled=False) is not None
                    for caption in ('Pokaż zawartość', 'Raport z podpisu', 'Anuluj')))


class _DownloadAuthorization:
    def __init__(self):
        self.confirmed = False
        self.request_handle = None
        self.sign_started = False
        self.sent = False
        self.pin_attempt = None
        self.pin_time = None
        self.message = MANUAL

    def advance(self, prompt, windows):
        """Handle only the access request opened by the verified update dialog."""
        self.message = MANUAL
        classname = prompt.element_info.class_name.casefold()
        if not self.confirmed and (yes := _confirm_update(prompt)) is not None:
            self.confirmed = True
            press_button(prompt, yes)
            return True

        if _is_data_request(prompt):
            if self.request_handle is not None and prompt.handle != self.request_handle:
                return False
            self.request_handle = prompt.handle
            sign = _update_button(prompt, 'Podpisz')
            send = _update_button(prompt, 'Wyślij')
            if sign is not None and send is None and not self.sign_started:
                self.sign_started = True
                press_button(prompt, sign)
                return True
            if (self.sign_started and send is not None and sign is None and not self.sent
                    and _update_button(prompt, 'Raport z podpisu') is not None):
                self.sent = True
                press_button(prompt, send)
                return True

        if classname != PIN_CLASS or not self.sign_started or self.sent:
            return False
        request = next((window for window in windows if window.handle == self.request_handle), None)
        if request is None or request.is_enabled() or not _is_data_request(request):
            return False
        if self.pin_attempt is not None:
            if self.pin_attempt == prompt.handle and monotonic() - self.pin_time < 3:
                return True
            self.message = 'Płatnik ponownie oczekuje na PIN. Sprawdź certyfikat w Płatniku.'
            return False
        pin = read_pin()
        if pin is None:
            self.message = 'Wpisz PIN w Płatniku. Na kolejne uruchomienia zapisz PIN certyfikatu w ustawieniach Biura.'
            return False
        self.pin_attempt = prompt.handle
        self.pin_time = monotonic()
        submit_pin(prompt, pin)
        return True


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
            and window.element_info.class_name not in INFRASTRUCTURE_WINDOWS]


def download_information(*, timeout=90):
    """Click the documented update action and report its observed state."""
    config = filing_config(open_only=True)
    main = main_window(config).wrapper_object()
    return _download_for_current(main, config['executable'], timeout=timeout).message


def _require_free_main(main, dialogs):
    if not main.is_enabled() or any(dialog.is_enabled() for dialog in dialogs()):
        raise ReadError('ScreenUnavailable', detail='Najpierw zakończ otwarte okno w Płatniku.')


def _read_result(main, dialog, dialogs, message, *, close_result):
    if not close_result:
        return _UpdateOutcome(message, report_reached=True)

    interrupted = _UpdateOutcome('Płatnik wyświetlił raport. Zamknij okno wyniku w Płatniku, aby kontynuować.',
                                 report_reached=True)
    try:
        windows = dialogs()
        live = next((window for window in windows if window.handle == dialog.handle), None)
        if (live is None or not live.is_enabled() or live.element_info.class_name != dialog.element_info.class_name
                or any(window.handle != dialog.handle and window.is_enabled() for window in windows)):
            return interrupted
        titled = _is_update_dialog(live)
        if not (_update_button(live, REPORT) if titled else _known_updater(live)):
            return interrupted
        close = _update_button(live, 'Zamknij')
        if close is None or menu_label(close.window_text()) != menu_label('Zamknij'):
            return interrupted
        _press_update_button(live, close)
        deadline = monotonic() + 10
        while monotonic() < deadline:
            windows = dialogs()
            if not any(window.handle == dialog.handle for window in windows):
                if any(window.is_enabled() for window in windows):
                    return interrupted
                if main.is_enabled():
                    return _UpdateOutcome(message, report_reached=True, ready_for_next=True)
            sleep(POLL_INTERVAL)
    except Exception as error:
        logger.debug('platnik_update_report_close_failed error_type=%s', type(error).__name__)
    return interrupted


def _download_for_current(main, executable, *, timeout=90, close_result=False, notice=None, stop=None):
    pid = main.process_id()

    def dialogs():
        return _process_dialogs(main.handle, pid, executable)

    _require_free_main(main, dialogs)
    _open_update_menu(main)
    deadline = monotonic() + 15
    while monotonic() < deadline:
        active = [dialog for dialog in dialogs() if dialog.is_enabled()]
        if len(active) > 1:
            return _UpdateOutcome(MANUAL)
        if active:
            update = active[0]
            titled = _is_update_dialog(update)
            if titled and (button := _update_button(update, *DOWNLOAD)):
                handle = update.handle
                _press_download(update, button)
                break
            if _known_updater(update):
                # This version starts the update immediately after the menu command.
                handle = update.handle
                break
            if not titled:
                return _UpdateOutcome(MANUAL)
        sleep(POLL_INTERVAL)
    else:
        raise ReadError('ScreenUnavailable', detail='Płatnik nie udostępnił przycisku „Pobierz aktualizację”.')

    started = monotonic()
    deadline = started + timeout
    operator_deadline = started + max(timeout, OPERATOR_WAIT_SECONDS)
    waiting_for_operator = False
    update_class = update.element_info.class_name
    authorization = _DownloadAuthorization()
    while monotonic() < deadline:
        current = dialogs()
        update = next((dialog for dialog in current if dialog.handle == handle), None)
        other = [dialog for dialog in current if dialog.handle != handle and dialog.is_enabled()]
        if other:
            if len(other) != 1 or not _known_updater(other[0]):
                if update is None or update.element_info.class_name != update_class or not _is_update_dialog(update):
                    return _UpdateOutcome(MANUAL)
                if stop is not None and stop.is_set():
                    return _UpdateOutcome('Przerwano oczekiwanie. Płatnik pozostawił otwarty komunikat.')
                if len(other) == 1 and not update.is_enabled() and authorization.advance(other[0], current):
                    waiting_for_operator = False
                    deadline = max(deadline, monotonic() + timeout)
                    sleep(POLL_INTERVAL)
                    continue
                message = authorization.message if len(other) == 1 else MANUAL
                if not close_result:
                    return _UpdateOutcome(message)
                if not waiting_for_operator:
                    waiting_for_operator = True
                    deadline = max(deadline, operator_deadline)
                    if notice is not None:
                        notice(message + ' Biuro poczeka na obsłużenie komunikatu.')
                sleep(POLL_INTERVAL)
                continue
            update, = other
            handle = update.handle
            update_class = update.element_info.class_name
        if update is None or update.element_info.class_name != update_class:
            return _UpdateOutcome('Okno aktualizacji w Płatniku zostało zamknięte lub zmienione. '
                                  'Sprawdź wynik w Dzienniku operacji.')
        if update.is_enabled():
            waiting_for_operator = False
        elif waiting_for_operator and stop is not None and stop.is_set():
            return _UpdateOutcome('Przerwano oczekiwanie. Płatnik pozostawił otwarty komunikat.')
        titled = _is_update_dialog(update)
        if titled and update.is_enabled() and _update_button(update, REPORT) and _update_button(update, 'Zamknij'):
            return _read_result(main, update, dialogs,
                                'Płatnik wyświetlił wynik aktualizacji. Szczegóły są pod przyciskiem „Przebieg aktualizacji”.',
                                close_result=close_result)
        updater = _known_updater(update)
        if updater and update.is_enabled() and _update_button(update, 'Zamknij'):
            return _read_result(main, update, dialogs,
                                'Płatnik wyświetlił wynik aktualizacji. Sprawdź raport w Płatniku.',
                                close_result=close_result)
        if not (titled or updater):
            return _UpdateOutcome(MANUAL)
        sleep(POLL_INTERVAL)
    if waiting_for_operator:
        return _UpdateOutcome('Minął czas oczekiwania na obsłużenie komunikatu w Płatniku. Sprawdź bieżący wynik.')
    return _UpdateOutcome('Pobieranie uruchomiono w Płatniku. Aktualizacja nie pokazała wyniku w wyznaczonym czasie.')


def download_all_information(payers, *, progress=None, stop=None, notice=None):
    """Switch payer context, update and close one verified report at a time."""
    payers = list(payers)
    total = len(payers)
    result = {'total': total, 'finished': 0, 'not_found': 0, 'remaining': payers,
              'error': None, 'message': ''}
    if not payers:
        result['message'] = 'Brak płatników do aktualizacji.'
        return result

    try:
        config = filing_config(open_only=True)
        executable = config['executable']
        main = main_window(config).wrapper_object()
        pid = main.process_id()
        with menu_ocr() as engine:
            for index, payer in enumerate(payers):
                result['remaining'] = payers[index:]
                if stop is not None and stop.is_set():
                    result['message'] = 'Przerwano przed rozpoczęciem aktualizacji kolejnego płatnika.'
                    return result
                _require_free_main(main, lambda: _process_dialogs(main.handle, pid, executable))
                if progress is not None:
                    progress(index + 1, total, payer['symbol'])
                try:
                    select_company(main, payer, engine, open_sent_sets=False)
                except RowNotFound:
                    # The verified selector has already closed. No update was launched.
                    result['not_found'] += 1
                    continue
                outcome = _download_for_current(main, executable, close_result=True, notice=notice, stop=stop)
                if outcome.report_reached:
                    result['finished'] += 1
                    result['remaining'] = payers[index + 1:]
                if not outcome.ready_for_next:
                    result['message'] = outcome.message
                    return result
    except ReadError as error:
        result['error'] = error.detail or ERRORS[error.code]
        return result
    except Exception as error:
        logger.debug('platnik_update_batch_interrupted error_type=%s', type(error).__name__)
        result['error'] = 'Nie udało się dokończyć aktualizacji. Sprawdź bieżące okno w Płatniku.'
        return result

    result['remaining'] = []
    result['message'] = (f"Płatnik wyświetlił raport dla {result['finished']} z {total} płatników. "
                         f"Nie znaleziono w rejestrze: {result['not_found']}. Sprawdź wyniki w Dzienniku operacji.")
    return result
