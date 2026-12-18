"""Switch Płatnik's payer context and retrieve individual sent-set receipts."""
from contextlib import suppress
import re
import unicodedata
from time import monotonic, sleep

from app.integrations.platnik.gui_desktop import (
    SET_WINDOW, advance_wizard, dialog_button, main_window, post_menu, process_image, read_native_text,
    wait_for_confirmation_step,
)
from app.integrations.platnik.gui_evidence import ERRORS, ReadError, label
from app.integrations.platnik.gui_filing import (
    desktop_windows, filing_config, find_wizard, menu_popups, open_accessible_menu, press_button,
)
from app.integrations.platnik.gui_menu_text import (
    caption_points, click_caption, click_on_control, foreground_owns_control, keyboard_focus_within,
    menu_ocr, read_control, selected_row_point,
)


PAYER_PICKER_CLASS = 'TfWybierzPlatnika'
CHOOSE_PAYER = 'Wybierz do kontekstu'
ROW_LOOKUP_TIMEOUT = 30


class RowNotFound(Exception):
    pass


def _wait(find, detail, *, timeout=15):
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        if value := find():
            return value
        sleep(0.2)
    raise ReadError('ScreenUnavailable', detail=detail)


def _window(pid, classname):
    matches = [w for w in desktop_windows()
               if w.process_id() == pid and w.element_info.class_name.casefold() == classname.casefold()]
    if len(matches) > 1:
        raise ReadError('ProfileMismatch')
    return matches[0] if matches else None


def _focus_window(window):
    import pywintypes
    import win32con
    import win32gui

    if not window.is_enabled():
        raise ReadError('ScreenUnavailable', detail='Okno Płatnika jest zablokowane przez inny dialog.')
    if foreground_owns_control(window.handle):
        return
    try:
        if win32gui.IsIconic(window.handle):
            win32gui.ShowWindow(window.handle, win32con.SW_RESTORE)
        # SetForegroundWindow expects the top-level form. The pywinauto
        # wrapper moves the mouse away and waits for the application to idle.
        win32gui.SetForegroundWindow(window.handle)
    except pywintypes.error:
        pass  # Windows can refuse foreground activation while another app is active.
    _wait(lambda: foreground_owns_control(window.handle), 'Uaktywnij okno Płatnika i wznów operację.', timeout=3)


def _key(control, keys, *, focus_point=None):
    from pywinauto.keyboard import send_keys

    if focus_point is None:
        _focus_window(control)
    else:
        if not foreground_owns_control(control.handle):
            raise ReadError('ScreenUnavailable', detail='Płatnik stracił fokus przed przewinięciem rejestru.')
        if not keyboard_focus_within(control.handle):
            click_on_control(control, focus_point)
            _wait(lambda: keyboard_focus_within(control.handle), 'Tabela Płatnika nie przyjęła fokusu klawiatury.',
                  timeout=2)
    if (not foreground_owns_control(control.handle)
            or (focus_point is not None and not keyboard_focus_within(control.handle))):
        raise ReadError('ScreenUnavailable', detail='Płatnik stracił fokus przed wysłaniem klawisza.')
    send_keys(keys)


def _grid(window):
    grids = [grid for grid in window.descendants(class_name='TdxDBGrid') if grid.is_visible() and grid.is_enabled()]
    if len(grids) != 1:
        raise ReadError('ScreenUnavailable', detail='Nie udało się rozpoznać tabeli w Płatniku.')
    return grids[0]


def column_rows(lines, header, top):
    """Locate cells by the live column header and assemble split OCR words by row."""
    words = [word for line in lines for word in line]
    heads = [(text, box) for text, box in words
             if label(text.strip('.:')) in header and top <= box[1] <= top + 50]
    if len(heads) != 1:
        return None
    _, (left, y, width, height) = heads[0]
    next_heading = min((x for _, (x, line_y, _, _) in words if x > left + width + 4
                        and abs(line_y - y) <= max(4, height // 2)), default=left + max(width + 12, 85))
    cells = [(text, box) for text, box in words
             if left - 12 <= box[0] < next_heading - 2 and box[1] > y + height]
    rows = []
    for text, (x, pos_y, w, h) in sorted(cells, key=lambda item: (item[1][1] + item[1][3] // 2, item[1][0])):
        point = (x + w // 2, pos_y + h // 2)
        if not rows or abs(rows[-1][0][1] - point[1]) > max(4, h // 2):
            rows.append((point, []))
        rows[-1][1].append((x, text))
    return [(label(' '.join(text for _, text in sorted(parts))), point) for point, parts in rows]


def _find_row(grid, headings, value, engine):
    def visible_rows():
        rows = column_rows(read_control(grid, engine), headings, grid.rectangle().top)
        if rows is None:
            raise ReadError('ScreenUnavailable', detail='Nie rozpoznano nagłówka kolumny w tabeli Płatnika.')
        return rows

    deadline = monotonic() + ROW_LOOKUP_TIMEOUT
    rows = visible_rows()
    if point := _matching_point(rows, value):
        return point
    if not rows:
        raise RowNotFound
    _key(grid, '^{HOME}', focus_point=rows[0][1])
    previous = None
    stayed_on_page = False
    for _ in range(100):
        if monotonic() >= deadline:
            raise ReadError('Timeout', detail='Płatnik nie odnalazł wiersza w wyznaczonym czasie.')
        sleep(0.2)
        rows = visible_rows()
        if rows and rows == previous:
            sleep(0.2)
            rows = visible_rows()
        if point := _matching_point(rows, value):
            return point
        same_page = rows == previous
        if not rows or (same_page and stayed_on_page):
            break
        # A first Page Down may move the selection within the visible page.
        stayed_on_page = same_page
        previous = rows
        _key(grid, '{PGDN}', focus_point=rows[0][1])
    raise RowNotFound


def _matching_point(rows, value):
    points = [point for cell, point in rows if cell == label(value)]
    if len(points) > 1:
        raise ReadError('ProfileMismatch', detail='W rejestrze Płatnika nie można jednoznacznie wskazać wiersza.')
    return points[0] if points else None


def _nip_field(picker, grid):
    # The identity pane below the grid starts with NIP and REGON on the same
    # line. Its next line contains PESEL and document identification.
    grid_rect = grid.rectangle()
    fields = [(edit.rectangle(), edit) for kind in ('TdxDBEdit', 'TdxDBMaskEdit')
              for edit in picker.descendants(class_name=kind) if edit.is_visible()]
    below_grid = [(rect, edit) for rect, edit in fields
                  if rect.top >= grid_rect.bottom and grid_rect.left <= rect.left < rect.right <= grid_rect.right]
    if below_grid:
        first, _ = min(below_grid, key=lambda entry: entry[0].top)
        row = sorted(((rect, edit) for rect, edit in below_grid if rect.top < first.bottom),
                     key=lambda entry: entry[0].left)
        if len(row) == 2 and row[0][0].right < row[1][0].left:
            return row[0][1]
    raise ReadError('ProfileMismatch', detail='Nie rozpoznano pola NIP pod tabelą rejestru płatników.')


def _selected_nip(field, expected, engine):
    raw = read_native_text(field).strip()
    if not re.fullmatch(r'[0-9 -]+', raw) or len(re.sub(r'\D', '', raw)) != 10:
        raw = ' '.join(word for line in read_control(field, engine, numeric=True) for word, _ in line)
    return bool(re.fullmatch(r'[0-9 -]+', raw) and re.sub(r'\D', '', raw) == expected)


def _context_loaded(main, symbol, engine, *, notice_attempts=None):
    pid = main.process_id()
    notice = _window(pid, 'TfKomunikatBox')
    if notice and notice.is_enabled():
        now = monotonic()
        if notice_attempts is not None and now < notice_attempts.get(notice.handle, 0):
            return False
        try:
            acknowledged = acknowledge_correction_deadline_notice(notice, engine)
        except ReadError:
            # The control may be visible before its text or buttons are ready.
            acknowledged = False
        except Exception:
            # The operator may close the dialog while its controls are being read.
            live_notice = _window(pid, 'TfKomunikatBox')
            if live_notice is not None and live_notice.handle == notice.handle:
                raise
            acknowledged = False
        if notice_attempts is not None:
            notice_attempts[notice.handle] = float('inf') if acknowledged else now + 1
        return False
    return main.is_enabled() and payer_title_matches(main, symbol)


def payer_title_matches(main, symbol):
    title = re.fullmatch(r'płatnik\s+[-–—]\s+(.+)', label(main.window_text()))
    return bool(title and title[1] == label(symbol))


def _is_correction_deadline_text(text):
    normalized = ''.join(char for char in unicodedata.normalize('NFKD', label(text))
                         if not unicodedata.combining(char)).replace('ł', 'l')
    correction = re.search(r'dokumentow (?:rozliczeniowych )?korygujacych|korekt dokumentow rozliczeniowych',
                           normalized)
    return bool(('termin' in normalized and correction)
                or ('nie mozna korygowac dokumentow rozliczeniowych' in normalized and '2021' in normalized))


def acknowledge_correction_deadline_notice(notice, engine):
    if (notice.element_info.class_name.casefold() != 'tfkomunikatbox'
            or not notice.is_enabled()):
        return False
    boxes = [box for box in notice.descendants(class_name='TRichEdit') if box.is_visible()]
    for box in boxes:
        text = box.window_text()
        if isinstance(text, str) and _is_correction_deadline_text(text):
            break
        with suppress(Exception):
            if _is_correction_deadline_text(read_native_text(box, limit=4096)):
                break
    else:
        text = ' '.join(word for box in boxes for line in read_control(box, engine) for word, _ in line)
        if not _is_correction_deadline_text(text):
            return False
    if button := dialog_button(notice, 'OK'):
        press_button(notice, button)
        return True
    return False


def _activate_payer(picker, grid, field, payer, engine):
    # The toolbar command activates the current selection even if a redraw
    # makes the highlighted symbol unreadable to OCR.
    buttons = [(bar, point) for bar in picker.descendants(class_name='TdxBarControl')
               for point in caption_points(read_control(bar, engine), (CHOOSE_PAYER,), entire_line=False)]
    if len(buttons) > 1:
        raise ReadError('ProfileMismatch', detail='W rejestrze płatników przycisk wyboru jest niejednoznaczny.')
    if buttons:
        target, point = buttons[0]
    else:
        target = grid
        point = selected_row_point(grid)
        if point is None:
            rows = column_rows(read_control(grid, engine), {'symbol'}, grid.rectangle().top)
            if not rows or not (point := _matching_point(rows, payer['symbol'])):
                raise ReadError('ScreenUnavailable', detail='Kliknij „Wybierz do kontekstu” dla zaznaczonego płatnika w rejestrze.')
    if not _selected_nip(field, payer['nip'], engine):
        raise ReadError('ProfileMismatch', detail='Nie udało się potwierdzić NIP-u wybranego płatnika.')
    click_on_control(target, point, double=not buttons)


def select_company(main, payer, engine, *, open_sent_sets=True, picker=None):
    from pywinauto.win32defines import WM_CLOSE

    pid = main.process_id()
    if picker is None:
        _key(main, '{F8}')
        picker = _wait(lambda: _window(pid, PAYER_PICKER_CLASS), 'Płatnik nie otworzył rejestru płatników.')
    _focus_window(picker)
    grid = _grid(picker)
    field = _nip_field(picker, grid)
    if not _selected_nip(field, payer['nip'], engine):
        try:
            point = _find_row(grid, {'symbol'}, payer['symbol'], engine)
        except RowNotFound:
            picker.post_message(WM_CLOSE)
            _wait(lambda: not _window(pid, PAYER_PICKER_CLASS), 'Płatnik nie zamknął rejestru płatników.')
            raise
        click_on_control(grid, point)
        _wait(lambda: _selected_nip(field, payer['nip'], engine),
              'Rejestr nie potwierdził NIP-u po zaznaczeniu płatnika.', timeout=3)
    current_picker = _window(pid, PAYER_PICKER_CLASS)
    if (current_picker is None or current_picker.handle != picker.handle or not current_picker.is_enabled()
            or _grid(current_picker).handle != grid.handle):
        raise ReadError('ScreenUnavailable', detail='Okno wyboru płatnika zmieniło się przed zatwierdzeniem.')
    if payer_title_matches(main, payer['symbol']) and _selected_nip(field, payer['nip'], engine):
        # Leave the verified payer context active when closing the registry.
        picker.post_message(WM_CLOSE)
    else:
        _activate_payer(picker, grid, field, payer, engine)

    def selection_submitted():
        live = _window(pid, PAYER_PICKER_CLASS)
        return live is None or (live.handle == picker.handle and not live.is_enabled())

    _wait(selection_submitted, 'Rejestr płatników pozostał otwarty. Sprawdź „Wybierz do kontekstu”.', timeout=5)
    notice_attempts = {}

    def context_ready():
        return (selection_submitted() and _context_loaded(main, payer['symbol'], engine, notice_attempts=notice_attempts)
                and _window(pid, PAYER_PICKER_CLASS) is None)

    _wait(context_ready, 'Płatnik nie potwierdził nazwy płatnika w głównym oknie.',
          timeout=45)
    if open_sent_sets:
        _key(main, '{F7}')


def _open_receipt_menu(details):
    heading, command = 'Narzędzia', 'Pobierz i rejestruj potwierdzenie'
    try:
        post_menu(details, heading, command)
        return
    except Exception:
        pass
    with suppress(Exception):
        if open_accessible_menu(details, command, heading=heading):
            return
    pid = details.process_id()
    popups = menu_popups(pid)
    if not popups:
        details.set_focus()
        if click_caption(pid, details.descendants(class_name='TdxBarControl'), (heading,), entire_line=False):
            popups = _wait(lambda: menu_popups(pid), 'Płatnik nie otworzył menu Narzędzia zestawu.', timeout=4)
    if not popups or not click_caption(pid, popups, (command,)):
        raise ReadError('ScreenUnavailable', detail='Nie odnaleziono polecenia pobrania potwierdzenia dla zestawu.')


def _download_set(main, executable, symbol, number, engine):
    from pywinauto.win32defines import WM_CLOSE

    if not _context_loaded(main, symbol, engine) or _window(main.process_id(), 'TfZestaw'):
        raise ReadError('ProfileMismatch', detail='Zmieniono kontekst płatnika lub otwarto inny zestaw.')
    grid = _grid(main)
    click_on_control(grid, _find_row(grid, {'numer', 'nr'}, number, engine), double=True)
    details = _wait(lambda: _window(main.process_id(), 'TfZestaw'), 'Płatnik nie otworzył zestawu.')
    title = re.fullmatch(SET_WINDOW, details.window_text().strip())
    if not title or int(title[1]) != int(number):
        raise ReadError('ProfileMismatch', detail='Otwarty zestaw ma inny numer niż oczekiwano.')
    registered = _download_receipt(details, executable)
    details.post_message(WM_CLOSE)
    _wait(lambda: not _window(main.process_id(), 'TfZestaw'), 'Okno zestawu pozostało otwarte.')
    return registered


def _download_receipt(details, executable):
    from pywinauto import Application
    from pywinauto.timings import TimeoutError as WindowTimeout

    pid = details.process_id()
    if process_image(pid) != executable or not details.is_enabled() or find_wizard(executable):
        raise ReadError('ProfileMismatch', detail='Zamknij komunikaty i kreatory Płatnika przed sprawdzeniem zestawu.')
    _open_receipt_menu(details)
    current = _wait(lambda: find_wizard(executable), 'Płatnik nie otworzył kreatora potwierdzenia zestawu.')
    wizard, plan, step = current
    if wizard.process_id() != pid or plan.mode != 'receipt' or plan.last != 5 or step != 1:
        raise ReadError('ProfileMismatch', detail='Płatnik otworzył inny kreator niż potwierdzenie pojedynczego zestawu.')
    app = Application(backend='win32').connect(process=pid, timeout=5)
    handle = wizard.handle
    advance_wizard(app, 1, 'Dalej >', press=press_button, expected_handle=handle)
    _, step = wait_for_confirmation_step(app, '[35]', timeout=90, expected_handle=handle)
    registered = True
    if step == 3:
        try:
            advance_wizard(app, 3, 'Dalej >', message='podpis złożony na potwierdzeniu został zweryfikowany poprawnie',
                           timeout=90, press=press_button, expected_handle=handle)
        except (WindowTimeout, ReadError) as error:
            if isinstance(error, ReadError) and error.code != 'ReadFailed':
                raise
            failed = find_wizard(executable)
            if not failed or failed[0].handle != handle or failed[2] != 3 or not failed[0].is_enabled():
                raise
            cancel = dialog_button(failed[0], 'Anuluj')
            if cancel is None:
                raise
            press_button(failed[0], cancel)
            registered = False
    if registered:
        advance_wizard(app, 5, 'Zakończ', message='potwierdzenie zostało zarejestrowane',
                       timeout=90, press=press_button, expected_handle=handle)
    _wait(lambda: not _window(pid, 'TfKreatorWysylki'), 'Kreator potwierdzenia pozostał otwarty.')
    return registered


def download_open_set_receipt():
    """Check the single open sent-set window without changing the payer context."""
    from pywinauto.timings import TimeoutError as WindowTimeout

    executable = filing_config(open_only=True)['executable']
    candidates = [window for window in desktop_windows()
                  if window.element_info.class_name.casefold() == 'tfzestaw'
                  and process_image(window.process_id()) == executable]
    if len(candidates) != 1:
        raise ReadError('ScreenUnavailable', detail='Otwórz jeden wysłany zestaw dokumentów w Płatniku.')
    details, = candidates
    title = re.fullmatch(SET_WINDOW, details.window_text().strip())
    if not title:
        raise ReadError('ProfileMismatch', detail='Nie udało się potwierdzić numeru otwartego zestawu.')
    try:
        registered = _download_receipt(details, executable)
    except WindowTimeout as error:
        raise ReadError('ScreenUnavailable', detail='Płatnik nie potwierdził wyniku na ekranie kreatora.') from error
    return {'set_number': int(title[1]), 'registered': registered}


def download_company_receipts(plan):
    result = {'registered': 0, 'unavailable': 0, 'not_found': 0,
              'total': sum(len(payer['sets']) for payer in plan), 'error': None}
    if not plan:
        return result
    from pywinauto.timings import TimeoutError as WindowTimeout

    try:
        config = filing_config()
        executable = config['executable']
        main = main_window(config).wrapper_object()
        if find_wizard(executable) or _window(main.process_id(), 'TfZestaw'):
            raise ValueError('Płatnik ma już otwarty zestaw lub kreator. Zamknij go przed pobieraniem.')
        with menu_ocr() as engine:
            for payer in plan:
                try:
                    select_company(main, payer, engine)
                except RowNotFound:
                    result['not_found'] += len(payer['sets'])
                    continue
                for number in payer['sets']:
                    try:
                        registered = _download_set(main, executable, payer['symbol'], number, engine)
                    except RowNotFound:
                        result['not_found'] += 1
                        continue
                    if registered:
                        result['registered'] += 1
                    else:
                        result['unavailable'] += 1
    except ReadError as error:
        result['error'] = error.detail or ERRORS[error.code]
    except ValueError as error:
        result['error'] = str(error)
    except WindowTimeout:
        result['error'] = 'Płatnik nie zakończył kroku w wyznaczonym czasie. Sprawdź otwarty kreator.'
    return result
