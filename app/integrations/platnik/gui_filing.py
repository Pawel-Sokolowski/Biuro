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
POPUP_CLASSES = ('TdxBarSubMenuControl', '#32768')
SELECT_ALL = ('Zaznacz wszystkie', 'Zaznacz wszystko', 'Zaznacz wszystkie zestawy', 'Wybierz wszystkie zestawy')
SELECT_ALL_CHECKS = (*SELECT_ALL, 'Zaznacz wszystkie / Usuń zaznaczenie')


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


def filing_config():
    from app.integrations.platnik.gui_agent import default_profile, load_config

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


def click_accessible(window, control, *, child=None, button='left'):
    """Click the current screen position of a verified control in the Płatnik process."""
    import win32gui
    import win32process
    from pywinauto.mouse import click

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


def open_accessible_menu(window, command):
    headings = matching_controls(window, 'MenuItem', ('Narzędzia',))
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


def _receipt_picker(window):
    if window.is_enabled():
        picker = dialog_button(window, 'Wybierz zestawy', 'a_wybierz_zestaw')
        if picker is None:
            raise ReadError('ScreenUnavailable', detail='Nie ma aktywnego przycisku „Wybierz zestawy” w kreatorze potwierdzeń.')
        press_button(window, picker)
    deadline = monotonic() + 45
    while monotonic() < deadline:
        if not window.is_enabled():
            matches = [entry for entry in desktop_windows()
                       if entry.process_id() == window.process_id() and entry.is_enabled()
                       and menu_label(entry.window_text()) == 'lista zestawów']
            if len(matches) == 1:
                return matches[0]
        sleep(0.2)
    raise ReadError('ScreenUnavailable', detail='Kreator potwierdzeń nie otworzył okna „Lista zestawów”.')


def _select_all_from_grid(picker):
    import win32gui
    from app.integrations.platnik.gui_menu_text import click_caption

    grids = [control for classname in ('TdxDBGrid', 'TdxGrid', 'TcxGrid', 'TcxGridSite')
             for control in picker.descendants(class_name=classname) if control.is_visible() and control.is_enabled()]
    # Some grids contain a site window. Use the innermost grid that receives input.
    grids = [grid for grid in grids if not any(win32gui.IsChild(grid.handle, other.handle) for other in grids)]
    if len(grids) != 1:
        return False
    grid, = grids
    pid = picker.process_id()
    click_accessible(picker, grid, child=grid.handle, button='right')
    deadline = monotonic() + 2
    while monotonic() < deadline:
        if popups := menu_popups(pid):
            items = []
            for popup in popups:
                with suppress(Exception):
                    items.extend(matching_controls(popup, 'MenuItem', SELECT_ALL))
            if len(items) == 1:
                with suppress(ReadError):
                    click_accessible(picker, items[0])
                    return True
            return click_caption(pid, popups, SELECT_ALL)
        sleep(0.15)
    return False


def _standard_receipt_list(picker):
    lists = [control for control in picker.descendants(class_name='SysListView32')
             if control.is_visible() and control.is_enabled()]
    return lists[0] if len(lists) == 1 else None


def _select_all_list_items(control):
    from pywinauto.win32defines import LVM_GETEXTENDEDLISTVIEWSTYLE, LVS_EX_CHECKBOXES, LVS_SINGLESEL

    count = control.item_count()
    checks = control.send_message(LVM_GETEXTENDEDLISTVIEWSTYLE) & LVS_EX_CHECKBOXES
    if checks:
        for index in range(count):
            item = control.get_item(index)
            if not item.is_checked():
                item.check()
        return all(control.get_item(index).is_checked() for index in range(count))
    if count > 1 and control.style() & LVS_SINGLESEL:
        return False
    for index in range(count):
        control.get_item(index).select()
    return control.get_selected_count() == count


def select_all_receipt_sets(wizard_window):
    picker = _receipt_picker(wizard_window)
    picker.set_focus()
    standard_list = _standard_receipt_list(picker)
    if standard_list is not None and standard_list.item_count() == 0:
        for window in (picker, wizard_window):
            cancel = dialog_button(window, 'Anuluj')
            if cancel is None:
                break
            press_button(window, cancel)
        return False
    if button := dialog_button(picker, *SELECT_ALL):
        press_button(picker, button)
    elif len(checks := matching_controls(picker, 'CheckBox', SELECT_ALL_CHECKS)) == 1:
        check, = checks
        if check.get_toggle_state() != 1:
            click_accessible(picker, check, child=check.handle or None)
        if check.get_toggle_state() != 1:
            raise ReadError('ScreenUnavailable', detail='Płatnik nie zaznaczył wszystkich zestawów do pobrania.')
    elif not (_select_all_list_items(standard_list) if standard_list is not None else _select_all_from_grid(picker)):
        raise ReadError('ScreenUnavailable', detail='Na liście zestawów nie znaleziono dostępnego polecenia „Zaznacz wszystkie”.')
    if (confirm := dialog_button(picker, 'OK')) is None:
        raise ReadError('ScreenUnavailable', detail='Płatnik nie udostępnił przycisku „OK” po zaznaczeniu zestawów.')
    press_button(picker, confirm)
    deadline = monotonic() + 15
    while monotonic() < deadline:
        if wizard_window.is_enabled() and dialog_button(wizard_window, *NEXT):
            return True
        sleep(0.2)
    raise ReadError('ScreenUnavailable', detail='Płatnik nie przyjął listy zestawów do pobrania.')


def start(mode, *, all_sets=False):
    if all_sets and mode != 'receipt':
        raise ValueError('Wybór wszystkich zestawów jest dostępny przy pobieraniu potwierdzeń.')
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
    if all_sets and wizard.first != 2:
        raise ValueError('Pobieranie wszystkich potwierdzeń wymaga kreatora grupowego. Zamknij kreator pojedynczego zestawu.')
    if wizard.first == 2 and step == 1:
        button = dialog_button(window, *NEXT) if window.is_enabled() else None
        if button is None:
            if all_sets:
                raise ReadError('ScreenUnavailable', detail='Płatnik zablokował krok powitalny kreatora grupowego pobierania.')
            raise ReadError('ScreenUnavailable', detail='W Płatniku kliknij „Dalej” w ekranie powitalnym i ponów w Biuro.')
        press_button(window, button)
        candidate = wait_for_wizard(executable, minimum_step=2)
        if candidate is None or candidate[1] != wizard or candidate[0].handle != window.handle:
            raise ReadError('ScreenUnavailable', detail='Sprawdź ekran wyboru zestawów w Płatniku i ponów w Biuro.')
        window, wizard, step = candidate
        opened = True
    if all_sets:
        if step != wizard.first:
            raise ValueError('Płatnik ma już rozpoczęte pobieranie. Zamknij ten kreator przed nowym pobraniem dla wszystkich firm.')
        if not select_all_receipt_sets(window):
            return None, 'Płatnik nie ma zestawów do pobrania potwierdzeń.'
        return FilingSession(executable, window.process_id(), window.handle, wizard, step, bulk_receipts=True), None
    if step != wizard.first:
        raise ValueError('W Płatniku wybierz zestawy w odpowiednim kreatorze. Zatrzymaj się, gdy przycisk „Dalej” jest aktywny.')
    ready = window.is_enabled() and dialog_button(window, *NEXT)
    if wizard.first == 2 and (opened or not ready):
        if window.is_enabled() and not ready:
            picker = dialog_button(window, 'Wybierz zestawy', 'a_wybierz_zestaw')
            if picker is not None:
                press_button(window, picker)
        return None, 'Wybierz zestawy w Płatniku, zatwierdź listę przyciskiem „OK” i kliknij ponownie ten sam przycisk w Biuro.'
    if not ready:
        raise ValueError('Sprawdź komunikaty Płatnika. Wróć do Biuro, gdy „Dalej” w kreatorze będzie aktywny.')
    return FilingSession(executable, window.process_id(), window.handle, wizard, step), None


def press_button(window, button):
    """Click a live, verified child control, including Delphi buttons."""
    import win32gui

    handle = button.handle
    if (not interactive_desktop() or not handle or not win32gui.IsChild(window.handle, handle)
            or not win32gui.IsWindowVisible(handle) or not win32gui.IsWindowEnabled(handle)):
        raise ReadError('ScreenUnavailable')
    classname = win32gui.GetClassName(handle)
    if classname not in ('Button', 'TButton', 'TCorelButton'):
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


@dataclass
class FilingSession:
    executable: Path
    pid: int
    handle: int
    wizard: Wizard
    step: int
    invoked: set = field(default_factory=set)
    pin_steps: set = field(default_factory=set)
    bulk_receipts: bool = False

    def _action(self, window, key, *captions):
        if key not in self.invoked and (button := dialog_button(window, *captions)):
            self.invoked.add(key)
            press_button(window, button)
            return True
        return False

    def _modal(self, windows):
        active = [window for window in windows if window.handle != self.handle and window.is_enabled()
                  and window.element_info.class_name != 'TApplication']
        if not active:
            return None
        if len(active) != 1:
            return 'Sprawdź otwarte komunikaty w Płatniku i wznów pracę.'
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
        return 'Przeczytaj komunikat Płatnika i wznów po jego obsłużeniu.'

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
            windows = [window for window in desktop_windows() if window.process_id() == self.pid]
            dialog = next((window for window in windows if window.handle == self.handle), None)
            if dialog is None:
                return {'closed': True, 'finished': (self.wizard.last, 'Zakończ') in self.invoked}
            identified = identify(dialog)
            if not identified or identified[0] != self.wizard or identified[1] < self.step:
                raise ReadError('ProfileMismatch')
            self.step = identified[1]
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
