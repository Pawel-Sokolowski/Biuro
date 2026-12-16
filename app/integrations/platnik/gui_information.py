"""Update payer information in order on the local Windows desktop."""
from dataclasses import dataclass
import logging
import re
import unicodedata
from time import monotonic, sleep

from app.integrations.platnik.gui_company_receipts import (
    PAYER_PICKER_CLASS, RowNotFound, acknowledge_correction_deadline_notice, select_company,
)
from app.integrations.platnik.gui_agent import load_certificate_driver_pin
from app.integrations.platnik.gui_desktop import accessible_window, main_window, menu_label, post_menu, process_image
from app.integrations.platnik.gui_evidence import ERRORS, ReadError
from app.integrations.platnik.gui_filing import (
    POPUP_CLASSES, CertificateDriverPin, click_accessible, desktop_windows, filing_config, menu_popups, open_accessible_menu,
    press_button, submit_pin,
)
from app.integrations.platnik.gui_menu_text import caption_points, click_caption, menu_ocr, read_control
from app.integrations.platnik.gui_pin import read_pin
from app.utils.polish_sort import polish_sort_key


MENU = 'Administracja'
ACTION = 'Aktualizuj komponenty programu i dane płatnika'
UPDATE_TITLE = 'Aktualizacja programu i danych płatnika'
DOWNLOAD = ('Pobierz aktualizację', 'Pobierz aktualizacje')
REPORT = 'Przebieg aktualizacji'
UPDATE_RESULT = 'Płatnik wyświetlił wynik aktualizacji.'
UPDATE_QUESTION = 'Dane płatnika nie są aktualne. Czy chcesz zaktualizować dane?'
MISSING_REQUEST_DATA = 'brak danych wymaganych do weryfikacji'
REQUEST_CLASS = 'tfrmpobieraniedanychzus'
PIN_CLASS = 'tfrmdlgnpin'
MANUAL = ('Płatnik oczekuje na obsłużenie komunikatu. Sprawdź otwarte okno i dokończ '
          'pobieranie w Płatniku, jeśli wymaga potwierdzenia, podpisu lub aktualizacji programu.')
POLL_INTERVAL = 0.25
OPERATOR_WAIT_SECONDS = 300
DOWNLOAD_TIMEOUT_SECONDS = 180
AGREEMENT_SETTLE_SECONDS = 5
NO_AGREEMENT_CONFIRMATION_SECONDS = 1
CORRECTION_NOTICE_GRACE_SECONDS = 5
INFRASTRUCTURE_WINDOWS = ('TApplication', 'SysShadow', 'Internet Explorer_Hidden', *POPUP_CLASSES)
CURRENT_REPORT_ROWS = ('komponenty i slowniki programu', 'dane w rejestrze platnika',
                       'statusy przetworzenia dokumentow')
CURRENT_REPORT_STATUSES = ('aktualne', 'zaktualizowane', 'zaktualizowano')
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _UpdateOutcome:
    message: str
    report_reached: bool = False
    ready_for_next: bool = False
    skipped: bool = False
    confirmed: bool = False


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


def _update_text(value):
    return ''.join(char for char in unicodedata.normalize('NFKD', menu_label(value))
                   if not unicodedata.combining(char)).replace('ł', 'l')


def _is_current_data_notice(dialog):
    if dialog.element_info.class_name != '#32770' or menu_label(dialog.window_text()) != menu_label('Płatnik'):
        return False
    labels = [child.window_text() for child in dialog.descendants(class_name='Static')
              if child.element_info.class_name == 'Static' and child.is_visible()]
    return bool(re.search(r'\bdane(?:\s+platnika)?\s+sa\s+(?:juz\s+)?aktualne\b', _update_text(' '.join(labels))))


def _dismiss_request_acknowledgement(dialog):
    if dialog.element_info.class_name != '#32770' or menu_label(dialog.window_text()) != menu_label('Płatnik'):
        return False
    if any(_update_button(dialog, caption) is not None for caption in ('Tak', 'Nie', 'Anuluj')):
        return False
    ok = _update_button(dialog, 'OK')
    if ok is None:
        return False
    press_button(dialog, ok)
    return True


def _is_data_request(dialog):
    return (dialog.element_info.class_name.casefold() == REQUEST_CLASS
            and all(_update_button(dialog, caption, enabled=False) is not None
                    for caption in ('Pokaż zawartość', 'Raport z podpisu', 'Anuluj')))


def _request_has_missing_data(dialog):
    labels = ' '.join(child.window_text() for child in dialog.descendants() if child.is_visible())
    return MISSING_REQUEST_DATA in menu_label(labels)


def _request_agreement_checkbox(dialog):
    controls = [control for control in accessible_window(dialog).descendants()
                if control.element_info.class_name == 'TdxCheckEdit'
                and control.is_visible() and control.is_enabled()]
    if len(controls) > 1:
        raise ReadError('ProfileMismatch')
    return controls[0] if controls else None


def _is_update_result(dialog):
    if not dialog.is_enabled() or _update_button(dialog, 'Zamknij') is None:
        return False
    if any(_update_button(dialog, *captions) for captions in (DOWNLOAD, ('Anuluj',), ('Przerwij',))):
        return False
    return bool((_is_update_dialog(dialog) and _update_button(dialog, REPORT)) or _known_updater(dialog))


def _report_confirms_update(dialog, engine):
    def all_current(words):
        text = _update_text(' '.join(words))
        statuses = '|'.join(CURRENT_REPORT_STATUSES)
        return all(re.search(rf'\b{row}[\s:–-]+(?:{statuses})\b', text)
                   for row in CURRENT_REPORT_ROWS)

    try:
        controls = accessible_window(dialog).descendants()
        if all_current(control.window_text() for control in controls if control.is_visible()):
            return True
        if engine is not None:
            lines = read_control(dialog, engine)
            if all_current(word for line in lines for word, _ in line):
                return True
            # Sparse OCR can put the label and its status in separate lines.
            statuses = list(caption_points(lines, CURRENT_REPORT_STATUSES, entire_line=True))
            return all(any(status_x > x and abs(status_y - y) <= 5 for status_x, status_y in statuses
                           for x, y in caption_points(lines, (row,), entire_line=False))
                       for row in CURRENT_REPORT_ROWS)
    except Exception as error:
        logger.debug('platnik_update_report_read_failed error_type=%s', type(error).__name__)
    return False


class _DownloadAuthorization:
    def __init__(self):
        self.confirmed = False
        self.request_handle = None
        self.sign_started = False
        self.sent = False
        self.pin_attempt = None
        self.pin_time = None
        self.agreement_clicked = False
        self.no_send_since = None
        self.already_current = False
        self.deadline_notice_attempts = {}
        self.message = MANUAL
        self.skipped = False

    def advance(self, prompt, windows, engine=None):
        """Handle verified update prompts and the known correction-deadline notice."""
        self.message = MANUAL
        classname = prompt.element_info.class_name.casefold()
        if classname == 'tfkomunikatbox':
            now = monotonic()
            if now < self.deadline_notice_attempts.get(prompt.handle, 0):
                return False
            self.deadline_notice_attempts[prompt.handle] = now + 1
            try:
                if engine is None:
                    with menu_ocr() as engine:
                        acknowledged = acknowledge_correction_deadline_notice(prompt, engine)
                else:
                    acknowledged = acknowledge_correction_deadline_notice(prompt, engine)
            except ReadError as error:
                logger.debug('platnik_deadline_notice_read_failed error_code=%s', error.code)
                return False
            if acknowledged:
                self.deadline_notice_attempts[prompt.handle] = float('inf')
            return acknowledged

        if not self.confirmed and (yes := _confirm_update(prompt)) is not None:
            self.confirmed = True
            press_button(prompt, yes)
            return True

        if _is_current_data_notice(prompt):
            ok = _update_button(prompt, 'OK')
            if ok is not None:
                self.already_current = True
                self.message = 'Dane płatnika są aktualne.'
                press_button(prompt, ok)
                return True

        if classname == '#32770':
            request = next((window for window in windows
                            if window.handle != prompt.handle and _is_data_request(window)), None)
            if request is not None and not request.is_enabled() and _dismiss_request_acknowledgement(prompt):
                self.no_send_since = None
                return True

        if _is_data_request(prompt):
            if self.request_handle is not None and prompt.handle != self.request_handle:
                return False
            self.request_handle = prompt.handle
            sign = _update_button(prompt, 'Podpisz')
            send = _update_button(prompt, 'Wyślij')
            if sign is not None and send is None and not self.sign_started:
                self.no_send_since = None
                self.sign_started = True
                press_button(prompt, sign)
                return True
            cancel = _update_button(prompt, 'Anuluj')
            disabled_sign = _update_button(prompt, 'Podpisz', enabled=False)
            no_send = sign is None and send is None and disabled_sign is not None and cancel is not None
            if no_send:
                agreement = _request_agreement_checkbox(prompt)
                if agreement is not None and not self.agreement_clicked:
                    click_accessible(prompt, agreement)
                    self.agreement_clicked = True
                    self.no_send_since = monotonic()
                    return True
                if agreement is None and _request_has_missing_data(prompt):
                    self.skipped = True
                    self.message = 'Pominięto płatnika: brak danych wymaganych do wysłania.'
                    press_button(prompt, cancel)
                    return True
                now = monotonic()
                if self.no_send_since is None:
                    self.no_send_since = now
                settle_seconds = (AGREEMENT_SETTLE_SECONDS if self.agreement_clicked
                                  else NO_AGREEMENT_CONFIRMATION_SECONDS)
                if now - self.no_send_since >= settle_seconds and not self.sent:
                    self.skipped = True
                    self.message = 'Pominięto płatnika: Płatnik nie udostępnił opcji wysyłki.'
                    press_button(prompt, cancel)
                return True
            self.no_send_since = None
            if (send is not None and sign is None and not self.sent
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


def _process_dialogs(main_handle, pid, executable, *, windows=None):
    if process_image(pid) != executable:
        raise ReadError('AppUnavailable')
    if windows is None:
        windows = desktop_windows()
    return [window for window in windows if window.process_id() == pid and window.handle != main_handle
            and window.element_info.class_name not in INFRASTRUCTURE_WINDOWS]


def download_information(*, timeout=DOWNLOAD_TIMEOUT_SECONDS):
    """Run the verified update flow through its result window."""
    config = filing_config(open_only=True)
    main = main_window(config).wrapper_object()
    return _download_for_current(main, config['executable'], timeout=timeout, close_result=True).message


def _require_free_main(main, dialogs):
    if not main.is_enabled() or any(dialog.is_enabled() for dialog in dialogs()):
        raise ReadError('ScreenUnavailable', detail='Najpierw zakończ otwarte okno w Płatniku.')


def _read_result(main, dialog, dialogs, message, *, close_result, skipped=False, already_current=False, engine=None):
    confirmed = not skipped and (already_current or _report_confirms_update(dialog, engine))
    if not close_result:
        return _UpdateOutcome(message, report_reached=True, skipped=skipped, confirmed=confirmed)

    interrupted = _UpdateOutcome('Płatnik wyświetlił raport. Zamknij okno wyniku w Płatniku, aby kontynuować.',
                                 report_reached=True, skipped=skipped, confirmed=confirmed)
    try:
        windows = dialogs()
        live = next((window for window in windows if window.handle == dialog.handle), None)
        if (live is None or not live.is_enabled() or live.element_info.class_name != dialog.element_info.class_name
                or any(window.handle != dialog.handle and window.is_enabled() for window in windows)):
            return interrupted
        if not _is_update_result(live):
            return interrupted
        close = _update_button(live, 'Zamknij')
        if close is None or menu_label(close.window_text()) != menu_label('Zamknij'):
            return interrupted
        if (live.element_info.class_name.casefold() == 'tfaktualizacja'
                and _update_button(live, 'Anuluj', enabled=False) is not None):
            from pywinauto.win32defines import WM_CLOSE

            # The completed Delphi dialog supports window close. Address the
            # verified window directly instead of depending on screen focus.
            live.post_message(WM_CLOSE)
        else:
            _press_update_button(live, close)
        deadline = monotonic() + 10
        while monotonic() < deadline:
            windows = dialogs()
            if not any(window.handle == dialog.handle for window in windows):
                if any(window.is_enabled() for window in windows):
                    return interrupted
                if main.is_enabled():
                    return _UpdateOutcome(message, report_reached=True, ready_for_next=True, skipped=skipped,
                                          confirmed=confirmed)
            sleep(POLL_INTERVAL)
    except Exception as error:
        logger.debug('platnik_update_report_close_failed error_type=%s', type(error).__name__)
    return interrupted


def _download_for_current(main, executable, *, timeout=DOWNLOAD_TIMEOUT_SECONDS, close_result=False,
                          wait_for_operator=False, notice=None, stop=None, engine=None):
    pid = main.process_id()

    def dialogs(windows=None):
        return _process_dialogs(main.handle, pid, executable, windows=windows)

    _require_free_main(main, dialogs)
    driver_config = load_certificate_driver_pin(executable)
    driver_pin = CertificateDriverPin(driver_config, pid) if driver_config else None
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
            if titled and _is_update_result(update):
                return _read_result(main, update, dialogs, UPDATE_RESULT, close_result=close_result, engine=engine)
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
    correction_notice = None
    correction_notice_until = 0
    while monotonic() < deadline:
        checking_driver = driver_pin is not None and authorization.sign_started and not authorization.sent
        visible = desktop_windows() if checking_driver else None
        current = dialogs(visible)
        if checking_driver:
            if stop is not None and stop.is_set():
                return _UpdateOutcome('Przerwano oczekiwanie na podpis certyfikatem.')
            request = next((dialog for dialog in current if dialog.handle == authorization.request_handle), None)
            owner_handle = (request.handle if request is not None and not request.is_enabled()
                            and _is_data_request(request) else None)
            driver_message = driver_pin.advance(visible, owner_handle=owner_handle)
            if driver_message is not None:
                if driver_message:
                    if not wait_for_operator:
                        return _UpdateOutcome(driver_message)
                    if not waiting_for_operator:
                        waiting_for_operator = True
                        deadline = max(deadline, operator_deadline)
                        if notice is not None:
                            notice(driver_message + ' Biuro poczeka na obsłużenie komunikatu.')
                sleep(POLL_INTERVAL)
                continue
        update = next((dialog for dialog in current if dialog.handle == handle), None)
        other = [dialog for dialog in current if dialog.handle != handle and dialog.is_enabled()]
        if other:
            if len(other) == 1 and other[0].element_info.class_name.casefold() == 'tfkomunikatbox':
                if stop is not None and stop.is_set():
                    return _UpdateOutcome('Przerwano oczekiwanie. Płatnik pozostawił otwarty komunikat.')
                if authorization.advance(other[0], current, engine):
                    waiting_for_operator = False
                    deadline = max(deadline, monotonic() + timeout)
                    sleep(POLL_INTERVAL)
                    continue
                if correction_notice != other[0].handle:
                    correction_notice = other[0].handle
                    correction_notice_until = monotonic() + CORRECTION_NOTICE_GRACE_SECONDS
                if monotonic() < correction_notice_until:
                    sleep(POLL_INTERVAL)
                    continue
            if len(other) != 1 or not (_known_updater(other[0])
                                       or authorization.skipped and _is_update_result(other[0])):
                if update is None or update.element_info.class_name != update_class or not _is_update_dialog(update):
                    return _UpdateOutcome(MANUAL)
                if stop is not None and stop.is_set():
                    return _UpdateOutcome('Przerwano oczekiwanie. Płatnik pozostawił otwarty komunikat.')
                if len(other) == 1 and _is_current_data_notice(other[0]) \
                        and authorization.advance(other[0], current, engine):
                    waiting_for_operator = False
                    deadline = max(deadline, monotonic() + timeout)
                    sleep(POLL_INTERVAL)
                    continue
                if (len(other) == 1 and not update.is_enabled()
                        and authorization.advance(other[0], current, engine)):
                    waiting_for_operator = False
                    deadline = max(deadline, monotonic() + timeout)
                    sleep(POLL_INTERVAL)
                    continue
                message = authorization.message if len(other) == 1 else MANUAL
                if not wait_for_operator:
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
            if authorization.skipped and not current and main.is_enabled():
                return _UpdateOutcome(authorization.message, ready_for_next=True, skipped=True)
            if authorization.already_current and not current and main.is_enabled():
                return _UpdateOutcome(authorization.message, report_reached=True, ready_for_next=True, confirmed=True)
            return _UpdateOutcome('Okno aktualizacji w Płatniku zostało zamknięte lub zmienione. '
                                  'Sprawdź wynik w Dzienniku operacji.')
        if update.is_enabled():
            waiting_for_operator = False
        elif waiting_for_operator and stop is not None and stop.is_set():
            return _UpdateOutcome('Przerwano oczekiwanie. Płatnik pozostawił otwarty komunikat.')
        titled = _is_update_dialog(update)
        if _is_update_result(update):
            details = ('Szczegóły są pod przyciskiem „Przebieg aktualizacji”.' if titled
                       else 'Sprawdź raport w Płatniku.')
            message = (authorization.message if authorization.skipped or authorization.already_current
                       else f'{UPDATE_RESULT} {details}')
            return _read_result(main, update, dialogs,
                                message, close_result=close_result, skipped=authorization.skipped,
                                already_current=authorization.already_current, engine=engine)
        if not (titled or _known_updater(update)):
            return _UpdateOutcome(MANUAL)
        sleep(POLL_INTERVAL)
    if waiting_for_operator:
        return _UpdateOutcome('Minął czas oczekiwania na obsłużenie komunikatu w Płatniku. Sprawdź bieżący wynik.')
    return _UpdateOutcome('Pobieranie uruchomiono w Płatniku. Aktualizacja nie pokazała wyniku w wyznaczonym czasie.')


def download_all_information(payers, *, progress=None, stop=None, notice=None, record_confirmed=None):
    """Switch payer context, update and close one verified report at a time."""
    payers = sorted(payers, key=lambda payer: (polish_sort_key(payer['symbol']), payer['nip']))
    total = len(payers)
    result = {'total': total, 'finished': 0, 'not_found': 0, 'skipped': 0, 'unavailable': [],
              'remaining': payers,
              'error': None, 'message': ''}
    if not payers:
        result['message'] = 'Brak płatników do aktualizacji.'
        return result

    try:
        config = filing_config(open_only=True)
        executable = config['executable']
        main = main_window(config, allow_disabled=True).wrapper_object()
        pid = main.process_id()
        with menu_ocr() as engine:
            for index, payer in enumerate(payers):
                result['remaining'] = payers[index:]
                if stop is not None and stop.is_set():
                    result['message'] = 'Przerwano przed rozpoczęciem aktualizacji kolejnego płatnika.'
                    return result
                windows = _process_dialogs(main.handle, pid, executable)
                picker = None
                if (len(windows) == 1 and windows[0].is_enabled()
                        and windows[0].element_info.class_name.casefold() == PAYER_PICKER_CLASS.casefold()):
                    picker = windows[0]
                if picker is None:
                    _require_free_main(main, lambda: windows)
                if progress is not None:
                    progress(index + 1, total, payer['symbol'])
                if notice is not None:
                    notice('Wybieram kartotekę w rejestrze płatników…')
                try:
                    select_company(main, payer, engine, open_sent_sets=False, picker=picker)
                except RowNotFound:
                    # The verified selector has already closed. No update was launched.
                    result['not_found'] += 1
                    result['unavailable'].append(payer['symbol'])
                    continue
                if notice is not None:
                    notice('Potwierdzono kartotekę. Uruchamiam aktualizację…')
                outcome = _download_for_current(main, executable, close_result=True, wait_for_operator=True,
                                                notice=notice, stop=stop, engine=engine)
                if outcome.confirmed and record_confirmed is not None:
                    record_confirmed(payer)
                if outcome.skipped:
                    result['skipped'] += 1
                    result['unavailable'].append(payer['symbol'])
                if outcome.report_reached:
                    result['finished'] += 1
                    result['remaining'] = payers[index + 1:]
                elif outcome.ready_for_next:
                    result['remaining'] = payers[index + 1:]
                if not outcome.ready_for_next:
                    result['interrupted'] = True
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
                         f"Nie znaleziono w rejestrze: {result['not_found']}.")
    if result['skipped']:
        result['message'] += f" Pominięto bez danych do wysyłki: {result['skipped']}."
    result['message'] += ' Sprawdź wyniki w Dzienniku operacji.'
    return result
