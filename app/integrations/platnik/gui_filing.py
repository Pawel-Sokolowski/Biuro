"""Open and continue the local Płatnik filing wizards."""
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
import re
from time import monotonic, sleep

from app.integrations.platnik.gui_desktop import (
    accessible_window, dialog_button, interactive_desktop, main_window, menu_label, post_menu, process_image,
)
from app.integrations.platnik.gui_diagnostic_capture import discover_executable
from app.integrations.platnik.gui_evidence import ReadError
from app.integrations.platnik.gui_pin import read_pin


WIZARD_TITLE = re.compile(
    r'(kreator (?:grupowego )?(?:wysyłania zestawów do zus|potwierdzania zestawów))'
    r'\s*[-–—:]\s*krok\s*(\d+)\s*/\s*(\d+)',
)
NEXT = ('Dalej >', 'Dalej')
MAIN_WINDOW_CLASS = '05381030-963D-4779-BECA-0D7D49268EDB'
GROUP_MENU = {'send': 'Wyślij za wielu płatników', 'receipt': 'Pobierz za wielu płatników'}
SET_PICKER_CLASS = 'TfListaZestawowZamowien'
SET_PICKER_TIMEOUT_SECONDS = 10
POPUP_CLASSES = ('TdxBarSubMenuControl', '#32768')


@dataclass(frozen=True)
class Wizard:
    mode: str
    first: int
    last: int
    next_steps: frozenset[int]
    report: tuple[int, str] | None = None
    pin_steps: frozenset[int] = frozenset()
    pin_field_step: int | None = None


# The sending reports distinguish the actual transmission step from earlier
# updates and validation steps. The receipt paths have their own wizard IDs.
WIZARDS = {
    'kreator wysyłania zestawów do zus': Wizard('send', 1, 9, frozenset({1, 2, 3, 4, 5, 7}),
                                               (7, 'Raport z podpisywania'), frozenset({2, 5, 6}), 5),
    'kreator grupowego wysyłania zestawów do zus': Wizard('send', 2, 10, frozenset({2, 3, 5, 6, 8}),
                                                         (8, 'Raport z podpisywania'), frozenset({2, 3, 6, 7}), 6),
    'kreator potwierdzania zestawów': Wizard('receipt', 1, 5, frozenset({1, 3}),
                                            (3, 'Raport z pobierania')),
    'kreator grupowego potwierdzania zestawów': Wizard('receipt', 2, 6, frozenset({2, 4}),
                                                     (4, 'Raport z pobierania')),
}


def identify(window):
    if window.element_info.class_name.casefold() != 'tfkreatorwysylki':
        return None
    title = ' '.join(window.window_text().casefold().split())
    match = WIZARD_TITLE.fullmatch(title)
    if not match:
        return None
    wizard = WIZARDS[match[1]]
    step, total = int(match[2]), int(match[3])
    if total == wizard.last and 1 <= step <= total:
        return wizard, step
    return None


def desktop_windows():
    if not interactive_desktop():
        raise ReadError('DesktopUnavailable')
    from pywinauto import Desktop
    return Desktop(backend='win32').windows(visible_only=True)


@contextmanager
def automation():
    import pythoncom

    try:
        pythoncom.CoInitializeEx(pythoncom.COINIT_MULTITHREADED)
    except pythoncom.com_error as error:
        if error.hresult != -2147417850:  # RPC_E_CHANGED_MODE
            raise
        yield
        return
    try:
        yield
    finally:
        pythoncom.CoUninitialize()


def filing_config(*, open_only=False):
    from app.integrations.platnik.gui_agent import default_profile, load_config

    if open_only:
        try:
            executable = discover_executable(main_class=MAIN_WINDOW_CLASS)
        except ReadError as error:
            if error.code != 'AppUnavailable':
                raise
            raise ReadError('AppUnavailable', detail='Otwórz jedno okno Płatnika na tym samym pulpicie Windows co Biuro.') from None
        return {'executable': executable, 'backend': 'win32', 'window': {'class_name': MAIN_WINDOW_CLASS},
                'running_only': True}

    profile = default_profile()
    if not profile.is_file():
        try:
            executable = discover_executable()
        except ReadError as error:
            if error.code != 'AppUnavailable':
                raise
            raise ReadError('AppUnavailable', detail='Otwórz Płatnika na tym samym pulpicie Windows co Biuro.') from None
        config = {'executable': executable, 'window': {}}
    else:
        config = load_config(profile, full=False)
        executable = config['executable']
        if executable.name.casefold() == 'p2start.exe' and executable.with_name('p2.exe').is_file():
            config['launcher'] = executable
            config['executable'] = executable.with_name('p2.exe').resolve()
    main_class = config['window'].get('class_name') or MAIN_WINDOW_CLASS
    config.update(backend='win32', window={'class_name': main_class})
    if 'launcher' not in config:
        launcher = config['executable'].with_name('P2start.exe')
        if launcher.is_file():
            config['launcher'] = launcher
    return config


def find_wizard(executable):
    matches = []
    unsupported = False
    for window in desktop_windows():
        if (window.element_info.class_name.casefold() != 'tfkreatorwysylki'
                or process_image(window.process_id()) != executable):
            continue
        if found := identify(window):
            matches.append((window, *found))
        else:
            unsupported = True
    if unsupported:
        raise ValueError('Płatnik ma otwarty nierozpoznany kreator. Sprawdź jego tytuł i krok w Płatniku.')
    if len(matches) > 1:
        raise ValueError('W Płatniku jest otwarty więcej niż jeden kreator. Pozostaw tylko jeden.')
    return matches[0] if matches else None


def wait_for_wizard(executable, *, minimum_step):
    deadline = monotonic() + 15
    while monotonic() < deadline:
        if (candidate := find_wizard(executable)) and candidate[2] >= minimum_step:
            return candidate
        sleep(0.2)
    return None


def _set_picker(pid):
    matches = [window for window in desktop_windows()
               if window.process_id() == pid
               and window.element_info.class_name.casefold() == SET_PICKER_CLASS.casefold()]
    if len(matches) > 1:
        raise ReadError('ProfileMismatch')
    return matches[0] if matches else None


def _wait_for_set_picker(pid, executable, *, handle=None, timeout=15):
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        if process_image(pid) != executable:
            raise ReadError('ProfileMismatch')
        picker = _set_picker(pid)
        if picker is not None:
            if handle is not None and picker.handle != handle:
                raise ReadError('ProfileMismatch')
            if picker.is_enabled():
                return picker
        elif handle is not None:
            raise ReadError('ScreenUnavailable', detail='Lista zestawów zamknęła się przed zatwierdzeniem.')
        sleep(0.15)
    raise ReadError('ScreenUnavailable', detail='Płatnik nie otworzył listy zestawów do wysłania.')


def _wait_for_picker_ok(picker, executable):
    pid = picker.process_id()
    deadline = monotonic() + SET_PICKER_TIMEOUT_SECONDS
    while monotonic() < deadline:
        if process_image(pid) != executable:
            raise ReadError('ProfileMismatch')
        live = _set_picker(pid)
        if live is None or live.handle != picker.handle:
            raise ReadError('ScreenUnavailable', detail='Lista zestawów zamknęła się przed zatwierdzeniem.')
        if live.is_enabled() and (ok := dialog_button(live, 'OK')):
            return live, ok
        sleep(0.15)
    raise ReadError('ScreenUnavailable', detail=(
        'Płatnik nie aktywował „OK” po zaznaczeniu zestawów. Sprawdź listę; wysyłki nie rozpoczęto.'
    ))


def _wait_for_picker_closed(picker, executable):
    pid = picker.process_id()
    deadline = monotonic() + SET_PICKER_TIMEOUT_SECONDS
    while monotonic() < deadline:
        if process_image(pid) != executable:
            raise ReadError('ProfileMismatch')
        live = _set_picker(pid)
        if live is None:
            return
        if live.handle != picker.handle:
            raise ReadError('ProfileMismatch')
        sleep(0.15)
    raise ReadError('ScreenUnavailable', detail='Płatnik nie zamknął listy zestawów po zatwierdzeniu.')


def _select_all_group_sets(window, executable):
    identified = identify(window)
    if not identified or identified[0].first != 2 or identified[1] != 2:
        raise ReadError('ProfileMismatch')
    pid = window.process_id()
    if process_image(pid) != executable:
        raise ReadError('ProfileMismatch')

    picker = _set_picker(pid)
    if picker is None:
        choose = dialog_button(window, 'Wybierz zestawy', 'Wybierz zestawy...')
        if choose is None:
            raise ReadError('ScreenUnavailable', detail='Nie odnaleziono przycisku wyboru zestawów w kreatorze.')
        press_button(window, choose)
        picker = _wait_for_set_picker(pid, executable)
    else:
        picker = _wait_for_set_picker(pid, executable, handle=picker.handle)

    select_all = dialog_button(picker, 'Zaznacz wszystkie')
    if select_all is None:
        raise ReadError('ScreenUnavailable', detail=(
            'Nie odnaleziono polecenia „Zaznacz wszystkie” na liście zestawów; wysyłki nie rozpoczęto.'
        ))
    press_button(picker, select_all)
    picker, ok = _wait_for_picker_ok(picker, executable)
    press_button(picker, ok)
    _wait_for_picker_closed(picker, executable)

    candidate = wait_for_wizard(executable, minimum_step=2)
    if (candidate is None or candidate[0].handle != window.handle
            or candidate[1] != identified[0] or candidate[2] != 2):
        raise ReadError('ProfileMismatch', detail='Płatnik nie potwierdził wyboru zestawów w tym kreatorze.')
    window = candidate[0]
    if not window.is_enabled() or dialog_button(window, *NEXT) is None:
        raise ReadError('ScreenUnavailable', detail='Płatnik nie aktywował kroku dalszej weryfikacji zestawów.')
    return window


def click_accessible(window, control, *, child=None, button='left'):
    """Click the current screen position of a verified control in the Płatnik process."""
    import win32gui
    import win32process
    from pywinauto.mouse import click
    from app.integrations.platnik.gui_menu_text import foreground_owns_control

    if not interactive_desktop():
        raise ReadError('DesktopUnavailable')
    foreground = win32gui.GetForegroundWindow()
    if not foreground or win32process.GetWindowThreadProcessId(foreground)[1] != window.process_id():
        window.set_focus()
    point = control.rectangle().mid_point()
    target = win32gui.WindowFromPoint((point.x, point.y))
    if (not target or win32process.GetWindowThreadProcessId(target)[1] != window.process_id()
            or (child is not None and target != child and not win32gui.IsChild(child, target))):
        raise ReadError('ScreenUnavailable', detail='Odsłoń okno Płatnika na pulpicie i spróbuj ponownie.')
    root = win32gui.GetAncestor(target, 2)  # GA_ROOT
    if not root or not foreground_owns_control(target, menu_popup=win32gui.GetClassName(root) in POPUP_CLASSES):
        raise ReadError('ScreenUnavailable', detail='Inne okno Płatnika przejęło fokus przed kliknięciem.')
    if child is None:
        from pywinauto.uia_element_info import UIAElementInfo

        hit = UIAElementInfo.from_point(point.x, point.y)
        if control.element_info not in (hit, hit.parent):
            raise ReadError('ScreenUnavailable', detail='Wybierz polecenie z menu Płatnika i spróbuj ponownie.')
    click(coords=(point.x, point.y), button=button)


def open_group_wizard(config, mode):
    command = GROUP_MENU[mode]
    window = main_window(config).wrapper_object()
    try:
        post_menu(window, 'Narzędzia', command)
    except Exception:
        # Some Płatnik versions draw a separate Delphi menu. Use its accessible
        # captions when available. Menu positions and shortcuts are not stable.
        try:
            opened = open_accessible_menu(window, command)
        except ReadError as error:
            if error.code == 'DesktopUnavailable':
                raise
            opened = False
        except Exception:
            opened = False
        if not opened and mode == 'receipt':
            opened = open_drawn_receipt_menu(window, command)
        if not opened:
            with suppress(Exception):
                window.set_focus()
            if mode == 'receipt':
                raise ReadError('ScreenUnavailable', detail='Nie udało się włączyć polecenia „Pobierz za wielu płatników”. '
                                'Sprawdź aktywny kontekst płatnika i komunikaty Płatnika.') from None
            raise ReadError('ScreenUnavailable', detail=(
                f'Otwórz w Płatniku Narzędzia → {command}, potem kliknij ponownie przycisk w Biuro.'
            )) from None


def matching_controls(root, control_type, captions):
    wanted = {menu_label(text) for text in captions}
    return [item for item in accessible_window(root).descendants(control_type=control_type)
            if menu_label(item.window_text()) in wanted and item.is_visible() and item.is_enabled()]


def menu_popups(pid):
    return [entry for entry in desktop_windows()
            if entry.process_id() == pid and entry.element_info.class_name in POPUP_CLASSES]


def open_accessible_menu(window, command, *, heading='Narzędzia'):
    headings = matching_controls(window, 'MenuItem', (heading,))
    if len(headings) != 1:
        return False
    click_accessible(window, headings[0])
    deadline = monotonic() + 2
    while monotonic() < deadline:
        roots = [window, *menu_popups(window.process_id())]
        items = []
        for root in roots:
            for item in matching_controls(root, 'MenuItem', (command,)):
                if not any(existing.element_info == item.element_info for existing in items):
                    items.append(item)
        if len(items) == 1:
            click_accessible(window, items[0])
            return True
        sleep(0.15)
    return False


def open_drawn_receipt_menu(window, command):
    from app.integrations.platnik.gui_menu_text import click_caption

    pid = window.process_id()
    if (popups := menu_popups(pid)) and click_caption(pid, popups, (command,)):
        return True
    window.set_focus()
    toolbars = window.descendants(class_name='TdxBarControl')
    if not click_caption(pid, toolbars, ('Narzędzia',), entire_line=False):
        return False
    deadline = monotonic() + 2
    while monotonic() < deadline:
        if popups := menu_popups(pid):
            return click_caption(pid, popups, (command,))
        sleep(0.15)
    return False


def start(mode):
    config = filing_config()
    executable = config['executable']
    candidate = find_wizard(executable)
    opened = candidate is None
    if opened:
        open_group_wizard(config, mode)
        candidate = wait_for_wizard(executable, minimum_step=1)
        if candidate is None or candidate[1].first != 2:
            raise ReadError('ScreenUnavailable', detail='Płatnik nie otworzył kreatora. Sprawdź komunikaty i kontekst płatnika.')
    window, wizard, step = candidate
    if wizard.mode != mode:
        raise ValueError('W Płatniku jest otwarty kreator innej operacji. Wybierz odpowiadający mu przycisk w Biuro.')
    if wizard.first == 2 and step == 1:
        button = dialog_button(window, *NEXT) if window.is_enabled() else None
        if button is None:
            raise ReadError('ScreenUnavailable', detail='W Płatniku kliknij „Dalej” w ekranie powitalnym i ponów w Biuro.')
        press_button(window, button)
        candidate = wait_for_wizard(executable, minimum_step=2)
        if candidate is None or candidate[1] != wizard or candidate[0].handle != window.handle:
            raise ReadError('ScreenUnavailable', detail='Sprawdź ekran wyboru zestawów w Płatniku i ponów w Biuro.')
        window, wizard, step = candidate
        opened = True
    if step != wizard.first:
        raise ValueError('W Płatniku wybierz zestawy w odpowiednim kreatorze. Zatrzymaj się, gdy przycisk „Dalej” jest aktywny.')
    if wizard.first == 2:
        window = _select_all_group_sets(window, executable)
        ready = window.is_enabled() and dialog_button(window, *NEXT)
    else:
        ready = window.is_enabled() and dialog_button(window, *NEXT)
    if not ready:
        raise ValueError('Sprawdź komunikaty Płatnika. Wróć do Biuro, gdy „Dalej” w kreatorze będzie aktywny.')
    driver_pin = CertificateDriverPin(config.get('certificate_driver_pin'), window.process_id())
    return FilingSession(executable, window.process_id(), window.handle, wizard, step, driver_pin=driver_pin), None


def press_button(window, button):
    """Click a live, verified child control, including Delphi buttons."""
    import win32gui

    handle = button.handle
    if (not interactive_desktop() or not handle or not win32gui.IsChild(window.handle, handle)
            or not win32gui.IsWindowVisible(handle) or not win32gui.IsWindowEnabled(handle)):
        raise ReadError('ScreenUnavailable')
    classname = win32gui.GetClassName(handle)
    if (classname not in ('Button', 'TButton', 'TCorelButton')
            and not classname.casefold().startswith('windowsforms10.button.')):
        raise ReadError('ProfileMismatch')
    click_accessible(window, button, child=handle)


def pin_fields(window):
    return [field for classname in ('TMaskEdit', 'TEdit') for field in window.descendants(class_name=classname)
            if field.is_visible() and field.is_enabled() and field.style() & 0x20]  # ES_PASSWORD


def write_pin_field(field, pin):
    from ctypes import WinDLL, addressof, byref, c_size_t, create_unicode_buffer, memset, sizeof, wintypes

    if not interactive_desktop():
        raise ReadError('DesktopUnavailable')
    send = WinDLL('user32', use_last_error=True).SendMessageTimeoutW
    send.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
                     wintypes.UINT, wintypes.UINT, wintypes.LPVOID]
    send.restype = wintypes.LPARAM
    secret = create_unicode_buffer(pin)
    written = c_size_t()
    try:
        if not send(field.handle, 0x000C, 0, addressof(secret), 0x0002, 3000, byref(written)) or not written.value:
            raise ReadError('ReadFailed')
    finally:
        memset(addressof(secret), 0, sizeof(secret))


def submit_pin(window, pin):
    fields = pin_fields(window)
    button = dialog_button(window, 'OK')
    if len(fields) != 1 or button is None:
        raise ReadError('ProfileMismatch')
    write_pin_field(fields[0], pin)
    press_button(window, button)


def owned_by(window_handle, owner_handle, owner_pid):
    """Verify the specific Win32 owner chain across the driver process boundary."""
    import pywintypes
    import win32con
    import win32gui
    import win32process

    try:
        if not win32gui.IsWindow(owner_handle) or win32process.GetWindowThreadProcessId(owner_handle)[1] != owner_pid:
            return False
        seen = {window_handle}
        while window_handle := win32gui.GetWindow(window_handle, win32con.GW_OWNER):
            if window_handle == owner_handle:
                return True
            if window_handle in seen:
                break
            seen.add(window_handle)
    except (OSError, pywintypes.error):
        pass
    return False


class CertificateDriverPin:
    """One PIN entry into a configured external dialog per signing operation."""

    def __init__(self, profile, platnik_pid):
        self.profile = profile
        self.platnik_pid = platnik_pid
        self.existing = {window.handle for window in self._matches(desktop_windows())} if profile else set()
        self.attempt = None

    def _matches(self, windows):
        return [
            window for window in windows
            if window.process_id() != self.platnik_pid
            and window.element_info.class_name == self.profile['class_name']
            and window.window_text() == self.profile['title']
            and process_image(window.process_id()) == self.profile['executable']
        ]

    def advance(self, windows, *, owner_handle=None):
        if not self.profile:
            return None
        matches = self._matches(windows)
        if not matches:
            return None
        if len(matches) != 1 or matches[0].handle in self.existing:
            return 'Sprawdź otwarte okna PIN sterownika certyfikatu i wznów pracę.'
        prompt, = matches
        if owner_handle is None or not owned_by(prompt.handle, owner_handle, self.platnik_pid):
            return 'Sprawdź żądanie podpisu i wpisz PIN ręcznie. Biuro nie potwierdziło powiązania okna z Płatnikiem.'
        if self.attempt:
            handle, submitted_at = self.attempt
            if prompt.handle == handle and monotonic() - submitted_at < 3:
                return ''
            return 'Sterownik certyfikatu nadal oczekuje na PIN. Sprawdź komunikat i wpisz PIN ręcznie.'
        if not prompt.is_enabled():
            return ''
        controls = prompt.descendants()
        fields = [
            field for field in controls
            if (field.element_info.class_name.casefold() in ('edit', 'tedit', 'tmaskedit')
                or field.element_info.class_name.casefold().startswith('windowsforms10.edit.'))
            and field.is_visible() and field.is_enabled() and field.style() & 0x20
        ]
        buttons = [
            control for control in controls
            if (control.element_info.class_name in ('Button', 'TButton', 'TCorelButton')
                or control.element_info.class_name.casefold().startswith('windowsforms10.button.'))
            and control.is_visible() and control.is_enabled()
            and menu_label(control.window_text()) == menu_label(self.profile['button'])
        ]
        if len(fields) != 1 or len(buttons) != 1:
            return 'Nie rozpoznano pola PIN lub przycisku w oknie sterownika certyfikatu.'
        if (not interactive_desktop() or process_image(prompt.process_id()) != self.profile['executable']
                or not owned_by(prompt.handle, owner_handle, self.platnik_pid)):
            raise ReadError('ScreenUnavailable')
        pin = read_pin()
        if pin is None:
            return 'Wpisz PIN w oknie sterownika certyfikatu albo zapisz go w Biuro.'
        self.attempt = (prompt.handle, monotonic())
        write_pin_field(fields[0], pin)
        press_button(prompt, buttons[0])
        return ''


@dataclass
class FilingSession:
    executable: Path
    pid: int
    handle: int
    wizard: Wizard
    step: int
    invoked: set = field(default_factory=set)
    pin_steps: set = field(default_factory=set)
    driver_pin: CertificateDriverPin | None = None

    def _action(self, window, key, *captions):
        if key not in self.invoked and (button := dialog_button(window, *captions)):
            self.invoked.add(key)
            press_button(window, button)
            return True
        return False

    def _modal(self, windows):
        active = [window for window in windows if window.handle != self.handle and window.is_enabled()
                  and window.element_info.class_name not in ('TApplication', *POPUP_CLASSES)]
        if not active:
            return None
        classes = ', '.join(sorted({window.element_info.class_name for window in active}))[:160]
        blocked = f'Obsłuż komunikat Płatnika i wznów pracę. Okno: {classes}.'
        if len(active) != 1:
            return blocked
        window, = active
        classname = window.element_info.class_name
        if self.wizard.mode == 'send' and classname == 'TFrmPobieranieDanychZUS' and self.step == 2:
            for caption in ('Podpisz', 'Wyślij'):
                if self._action(window, (self.step, caption), caption):
                    break
            return None
        if classname == 'TFrmDlgNPin' and self.step in self.wizard.pin_steps:
            if self.step in self.pin_steps:
                return 'Płatnik ponownie prosi o PIN. Sprawdź kartę i wpisz PIN w Płatniku.'
            pin = read_pin()
            if pin is None:
                return 'Wpisz PIN w Płatniku albo zapisz go w Biuro, a następnie wznów.'
            self.pin_steps.add(self.step)
            submit_pin(window, pin)
            return None
        return blocked

    def _inline_pin(self, dialog):
        if self.step != self.wizard.pin_field_step:
            return None
        if self.step in self.pin_steps:
            return 'Sprawdź certyfikat i opcje podpisywania w Płatniku, a następnie wznów.'
        fields = pin_fields(dialog)
        if len(fields) != 1 or not dialog_button(dialog, 'Wyświetl certyfikat'):
            return 'Sprawdź certyfikat i pole PIN w kreatorze Płatnika, a następnie wznów.'
        pin = read_pin()
        if pin is None:
            return 'Wpisz PIN w Płatniku albo zapisz go w Biuro, a następnie wznów.'
        self.pin_steps.add(self.step)
        write_pin_field(fields[0], pin)
        return None

    def advance(self, *, timeout=180):
        deadline = monotonic() + timeout
        while monotonic() < deadline:
            if process_image(self.pid) != self.executable:
                raise ReadError('AppUnavailable')
            visible = desktop_windows()
            windows = [window for window in visible if window.process_id() == self.pid]
            dialog = next((window for window in windows if window.handle == self.handle), None)
            if dialog is None:
                return {'closed': True, 'finished': (self.wizard.last, 'Zakończ') in self.invoked}
            identified = identify(dialog)
            if not identified or identified[0] != self.wizard or identified[1] < self.step:
                raise ReadError('ProfileMismatch')
            self.step = identified[1]
            if self.driver_pin is not None and self.step in self.wizard.pin_steps:
                owner_handle = dialog.handle if not dialog.is_enabled() else None
                driver_message = self.driver_pin.advance(visible, owner_handle=owner_handle)
                if driver_message:
                    return {'closed': False, 'message': driver_message}
                if driver_message == '':
                    sleep(0.4)
                    continue
            if not dialog.is_enabled():
                if message := self._modal(windows):
                    return {'closed': False, 'message': message}
            elif self.step == self.wizard.last:
                self._action(dialog, (self.step, 'Zakończ'), 'Zakończ')
            elif self.step in self.wizard.next_steps and (self.step, 'Dalej') not in self.invoked:
                report = self.wizard.report
                if report is None or self.step != report[0] or dialog_button(dialog, report[1]):
                    if not self._action(dialog, (self.step, 'Dalej'), *NEXT):
                        if message := self._inline_pin(dialog):
                            return {'closed': False, 'message': message}
            sleep(0.4)
        return {'closed': False, 'message': f'Kreator zatrzymał się na kroku {self.step}. Sprawdź wynik w Płatniku i wznów.'}
