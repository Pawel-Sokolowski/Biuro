"""Capture structural metadata from a manual Płatnik wizard walkthrough."""
from datetime import datetime
import json
import os
from pathlib import Path
from queue import Empty, Queue
import re
import sys
from threading import Event, Lock, Thread
from time import sleep

from app.integrations.platnik.gui_desktop import interactive_desktop, process_image, uia_grid_metadata
from app.integrations.platnik.gui_evidence import ReadError

POLL_SECONDS = 0.5
MAX_CONTROLS_PER_WINDOW = 500
CAPTURE_FORMAT = 'biuro-platnik-wizard-capture-v2'
KEDU_WIZARD_CLASS = 'tfkreatorkedua'
KEDU_PHRASES = {
    'many_payers': r'\b(?:wielu|wszystkich)\s+płatników\b',
    'current_payer': r'\b(?:bieżącego|aktualnego|wybranego)\s+płatnika\b',
    'import_report': r'\b(?:raport|wynik|przebieg)\s+(?:z\s+)?importu\b',
    'imported_mention': r'(?<!nie )\bzaimportowano\b',
    'not_imported_mention': r'\bnie\s+zaimportowano\b',
    'critical_error': r'\bbł(?:ąd\s+krytyczny|ędy\s+krytyczne)\b',
}


def default_output_path():
    base = Path(os.getenv('LOCALAPPDATA') or Path.home()) / 'Biuro' / 'diagnostics'
    stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
    return base / f'platnik-wizard-{stamp}.json'


def classify_window(title, class_name=''):
    normalized = ' '.join(title.casefold().split())
    kind = 'other'
    if class_name.casefold() == KEDU_WIZARD_CLASS or ('kreator' in normalized and 'import' in normalized):
        kind = 'import_wizard'
    elif 'kreator' in normalized and any(word in normalized for word in ('potwierdz', 'pobier')):
        kind = 'confirmation_wizard'
    elif 'kreator grupowego wysyłania zestawów' in normalized:
        kind = 'group_send_wizard'
    elif 'kreator' in normalized and any(word in normalized for word in ('wysył', 'wysyl')):
        kind = 'send_wizard'
    elif 'lista zestaw' in normalized:
        kind = 'set_picker'
    elif 'płatnik' in normalized or 'platnik' in normalized:
        kind = 'platnik_window'

    step_match = re.search(r'\bkrok\s*(\d{1,2})(?:\s*/\s*(\d{1,2}))?', normalized)
    step = None
    if step_match:
        step = {'current': int(step_match[1]), 'total': int(step_match[2]) if step_match[2] else None}
    return {'kind': kind, 'step': step}


def kedu_indicators(raw):
    # Keep only fixed diagnostic tags. Captions and report text may identify payers.
    normalized = ' '.join(raw.casefold().split())
    return [name for name, pattern in KEDU_PHRASES.items() if re.search(pattern, normalized)]


def discover_executable(*, main_class=None):
    if not interactive_desktop():
        raise ReadError('DesktopUnavailable')
    from pywinauto import Desktop

    candidates = set()
    images = {}
    for window in Desktop(backend='win32').windows(visible_only=True):
        if main_class is not None and window.element_info.class_name.casefold() != main_class.casefold():
            continue
        pid = window.process_id()
        if pid not in images:
            images[pid] = process_image(pid)
        path = images[pid]
        if (path and path.name.casefold() in ('p2.exe', 'platnik.exe')
                and (main_class is not None or 'asseco' in str(path.parent).casefold())):
            candidates.add(path)
    if len(candidates) != 1:
        raise ReadError('AppUnavailable')
    return candidates.pop()


def safe_button_caption(raw):
    caption = ' '.join(str(raw or '').split())
    if (not caption or len(caption) > 80 or re.search(r'\d|@', caption)
            or re.search(r'\b(?:nip|pesel|pin|hasło|haslo)\b', caption, re.IGNORECASE)):
        return None
    return caption


class MouseClickListener:
    BUTTON_MESSAGES = {
        0x0201: 'left',
        0x0204: 'right',
        0x0207: 'middle',
        0x020B: 'xbutton',
    }

    def __init__(self):
        self._events = Queue()
        self._errors = Queue()
        self._process_ids = set()
        self._process_ids_lock = Lock()
        self._ready = Event()
        self._thread = Thread(target=self._listen, name='platnik-mouse-capture', daemon=True)
        self._thread_id = None
        self._startup_error = None

    def start(self):
        self._thread.start()
        if not self._ready.wait(5):
            raise TimeoutError('Mouse hook did not start.')
        self.raise_if_failed()

    def set_process_ids(self, process_ids):
        with self._process_ids_lock:
            self._process_ids = set(process_ids)

    def raise_if_failed(self):
        if self._startup_error is not None:
            raise RuntimeError('Mouse hook stopped unexpectedly.') from self._startup_error

    def drain(self):
        events = []
        while True:
            try:
                events.append(self._events.get_nowait())
            except Empty:
                return events

    def drain_errors(self):
        errors = []
        while True:
            try:
                errors.append(self._errors.get_nowait())
            except Empty:
                return errors

    def close(self):
        if not self._thread.is_alive():
            return
        if self._thread_id is not None:
            import win32api
            import win32con

            win32api.PostThreadMessage(self._thread_id, win32con.WM_QUIT, 0, 0)
        self._thread.join(timeout=5)
        if self._thread.is_alive():
            raise TimeoutError('Mouse hook did not stop.')

    def _listen(self):
        try:
            import ctypes
            from ctypes import wintypes

            import win32gui
            import win32process

            class Point(ctypes.Structure):
                _fields_ = [('x', wintypes.LONG), ('y', wintypes.LONG)]

            class MouseHookData(ctypes.Structure):
                _fields_ = [
                    ('point', Point),
                    ('mouse_data', wintypes.DWORD),
                    ('flags', wintypes.DWORD),
                    ('time', wintypes.DWORD),
                    ('extra_info', ctypes.c_size_t),
                ]

            callback_type = ctypes.WINFUNCTYPE(
                ctypes.c_ssize_t, ctypes.c_int, ctypes.c_size_t, ctypes.c_ssize_t,
            )
            user32 = ctypes.WinDLL('user32', use_last_error=True)
            kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
            user32.SetWindowsHookExW.argtypes = [
                ctypes.c_int, callback_type, ctypes.c_void_p, wintypes.DWORD,
            ]
            user32.SetWindowsHookExW.restype = ctypes.c_void_p
            user32.CallNextHookEx.argtypes = [
                ctypes.c_void_p, ctypes.c_int, ctypes.c_size_t, ctypes.c_ssize_t,
            ]
            user32.CallNextHookEx.restype = ctypes.c_ssize_t
            user32.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
            user32.UnhookWindowsHookEx.restype = wintypes.BOOL
            user32.PeekMessageW.argtypes = [
                ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT,
            ]
            user32.PeekMessageW.restype = wintypes.BOOL
            kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
            kernel32.GetModuleHandleW.restype = ctypes.c_void_p
            kernel32.GetCurrentThreadId.restype = wintypes.DWORD

            def on_mouse_event(code, message, data):
                if code >= 0 and message in self.BUTTON_MESSAGES:
                    try:
                        mouse = ctypes.cast(data, ctypes.POINTER(MouseHookData)).contents
                        control = win32gui.WindowFromPoint((mouse.point.x, mouse.point.y))
                        root = win32gui.GetAncestor(control, 2) if control else 0
                        root = root or control
                        if root:
                            pid = win32process.GetWindowThreadProcessId(root)[1]
                            with self._process_ids_lock:
                                is_target = pid in self._process_ids
                            if is_target:
                                button = self.BUTTON_MESSAGES[message]
                                if button == 'xbutton':
                                    button += '1' if mouse.mouse_data >> 16 == 1 else '2'
                                self._events.put({
                                    'clicked_at': datetime.now().astimezone().isoformat(timespec='milliseconds'),
                                    'button': button,
                                    'x': mouse.point.x,
                                    'y': mouse.point.y,
                                    'pid': pid,
                                    'window_hwnd': root,
                                    'window_class_name': win32gui.GetClassName(root),
                                    'control_hwnd': control,
                                    'control_class_name': win32gui.GetClassName(control),
                                })
                    except Exception as error:
                        self._errors.put(type(error).__name__)
                return user32.CallNextHookEx(None, code, message, data)

            message = wintypes.MSG()
            user32.PeekMessageW(ctypes.byref(message), None, 0, 0, 0)
            self._thread_id = kernel32.GetCurrentThreadId()
            callback = callback_type(on_mouse_event)
            hook = user32.SetWindowsHookExW(14, callback, kernel32.GetModuleHandleW(None), 0)
            if not hook:
                raise ctypes.WinError(ctypes.get_last_error())
            self._ready.set()
            try:
                win32gui.PumpMessages()
            finally:
                user32.UnhookWindowsHookEx(hook)
        except Exception as error:
            self._startup_error = error
            self._ready.set()


def rectangle(control):
    try:
        rect = control.rectangle()
        return {'left': rect.left, 'top': rect.top, 'right': rect.right, 'bottom': rect.bottom}
    except Exception:
        return None


def describe_backend(handle, backend, *, include_import_options=False):
    from pywinauto import Desktop

    if backend == 'uia' and include_import_options:
        from pywinauto.uia_defines import NoPatternInterfaceError

    window = Desktop(backend=backend).window(handle=handle)
    controls = []
    for control in window.wrapper_object().descendants():
        info = control.element_info
        control_type = getattr(info, 'control_type', None)
        item = {
            'control_type': control_type,
            'class_name': getattr(info, 'class_name', None),
            'auto_id': getattr(info, 'automation_id', None),
            'control_id': getattr(info, 'control_id', None),
            'rectangle': rectangle(control),
        }
        if control_type in ('Button', 'CheckBox', 'RadioButton', 'TabItem', 'MenuItem'):
            caption = safe_button_caption(control.window_text())
            if caption:
                item['caption'] = caption
        if backend == 'uia':
            item.update(uia_grid_metadata(info))
            is_import_option = include_import_options and item['class_name'] == 'TdxCheckEdit'
            if control_type == 'Text' or is_import_option:
                if indicators := kedu_indicators(control.window_text()):
                    item['kedu_indicators'] = indicators
            if is_import_option:
                try:
                    item['toggle_state'] = int(control.iface_toggle.CurrentToggleState)
                except NoPatternInterfaceError:
                    pass
        controls.append(item)
        if len(controls) >= MAX_CONTROLS_PER_WINDOW:
            break
    return {'controls': controls, 'controls_truncated': len(controls) == MAX_CONTROLS_PER_WINDOW}


def describe_win32_children(handle):
    import win32gui

    controls = []
    def collect(hwnd, _):
        class_name = win32gui.GetClassName(hwnd)
        item = {
            'class_name': class_name,
            'control_id': win32gui.GetDlgCtrlID(hwnd),
            'visible': bool(win32gui.IsWindowVisible(hwnd)),
            'enabled': bool(win32gui.IsWindowEnabled(hwnd)),
        }
        try:
            rect = win32gui.GetWindowRect(hwnd)
            item['rectangle'] = {'left': rect[0], 'top': rect[1], 'right': rect[2], 'bottom': rect[3]}
        except Exception:
            item['rectangle'] = None
        if class_name in ('Button', 'TButton', 'TCorelButton'):
            caption = safe_button_caption(win32gui.GetWindowText(hwnd))
            if caption:
                item['caption'] = caption
        controls.append(item)
        return len(controls) < MAX_CONTROLS_PER_WINDOW

    win32gui.EnumChildWindows(handle, collect, None)
    return {'controls': controls, 'controls_truncated': len(controls) == MAX_CONTROLS_PER_WINDOW}


def summarize_window(specification):
    wrapper = specification
    title = wrapper.window_text()
    handle = wrapper.handle
    class_name = wrapper.element_info.class_name
    classification = classify_window(title, class_name)
    backends = {}
    for backend in ('win32', 'uia'):
        try:
            backends[backend] = describe_backend(
                handle, backend, include_import_options=classification['kind'] == 'import_wizard',
            )
        except Exception as error:
            backends[backend] = {'error': type(error).__name__}
    try:
        win32_children = describe_win32_children(handle)
    except Exception as error:
        win32_children = {'error': type(error).__name__}
    return {
        **classification,
        'kedu_indicators': kedu_indicators(title),
        'hwnd': handle,
        'pid': specification.process_id(),
        'class_name': class_name,
        'visible': wrapper.is_visible(),
        'enabled': wrapper.is_enabled(),
        'rectangle': rectangle(wrapper),
        'win32_children': win32_children,
        'pywinauto': backends,
    }


def capture_windows(config):
    if not interactive_desktop():
        raise ReadError('DesktopUnavailable')
    from pywinauto import Desktop

    images = {}
    captured = []
    for window in Desktop(backend='win32').windows(visible_only=True):
        pid = window.process_id()
        if pid not in images:
            images[pid] = process_image(pid)
        if images[pid] != config['executable']:
            continue
        captured.append(summarize_window(window))
    return captured


def describe_click(event, windows):
    window = next((item for item in windows
                   if item.get('pid') == event['pid'] and item.get('hwnd') == event['window_hwnd']), None)
    control_candidates = []
    if window:
        backends = window.get('pywinauto') or {}
        sources = (
            (0, (backends.get('uia') or {}).get('controls', [])),
            (1, (backends.get('win32') or {}).get('controls', [])),
            (2, (window.get('win32_children') or {}).get('controls', [])),
        )
        for priority, controls in sources:
            for control in controls:
                bounds = control.get('rectangle')
                if not isinstance(bounds, dict):
                    continue
                if not (bounds.get('left', 1) <= event['x'] < bounds.get('right', 0)
                        and bounds.get('top', 1) <= event['y'] < bounds.get('bottom', 0)):
                    continue
                area = ((bounds['right'] - bounds['left']) * (bounds['bottom'] - bounds['top']))
                control_candidates.append((area, priority, control))
    control = min(control_candidates, default=(None, None, None), key=lambda item: (item[0], item[1]))[2]
    target = {
        'hwnd': event['control_hwnd'],
        'class_name': (control or {}).get('class_name') or event['control_class_name'],
    }
    if control:
        for key in ('control_type', 'control_id', 'auto_id'):
            if control.get(key) is not None:
                target[key] = control[key]
        caption_control = (
            control.get('control_type') in ('Button', 'CheckBox', 'RadioButton', 'TabItem', 'MenuItem')
            or control.get('class_name') in ('Button', 'TButton', 'TCorelButton')
        )
        if caption_control and (caption := safe_button_caption(control.get('caption'))):
            target['caption'] = caption
    return {
        'clicked_at': event['clicked_at'],
        'button': event['button'],
        'position': {'x': event['x'], 'y': event['y']},
        'window': {
            'hwnd': event['window_hwnd'],
            'pid': event['pid'],
            'class_name': (window or {}).get('class_name') or event['window_class_name'],
            'kind': (window or {}).get('kind'),
            'step': (window or {}).get('step'),
        },
        'control': target,
    }


def write_bundle(path, bundle):
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(json.dumps(bundle, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    temporary.replace(path)


def capture_wizard_walkthrough(config, output=None, *, report=print, poll_seconds=POLL_SECONDS):
    """Capture Płatnik window layouts and mouse clicks until Ctrl+C."""
    if sys.platform != 'win32':
        raise ValueError('Diagnostyka Płatnika wymaga Windows.')
    path = Path(output) if output is not None else default_output_path()
    path = path.expanduser().resolve()
    if path.exists():
        raise FileExistsError(f'Plik diagnostyczny już istnieje: {path}')
    path.parent.mkdir(parents=True, exist_ok=True)
    bundle = {
        'format': CAPTURE_FORMAT,
        'scope': ('UI structure, safe button captions, clicks and fixed KEDU indicators in Płatnik windows; '
                  'no screenshots, raw window titles, or field/table values.'),
        'captures': [],
        'clicks': [],
        'click_errors': [],
    }
    seen = set()
    previous_windows = []
    listener = MouseClickListener()
    interrupted = False

    def record_clicks(windows):
        updated = False
        listener.raise_if_failed()
        for error_type in listener.drain_errors():
            if error_type not in bundle['click_errors']:
                bundle['click_errors'].append(error_type)
                updated = True
                report(f'Nie udało się rozpoznać celu kliknięcia ({error_type}).')
        for event in listener.drain():
            bundle['clicks'].append(describe_click(event, windows))
            updated = True
            report(f'Zarejestrowano kliknięcie Płatnika nr {len(bundle["clicks"])} ({event["button"]}).')
        if updated:
            write_bundle(path, bundle)

    waiting = True
    try:
        listener.start()
        report('Przechwytywanie aktywne. Przejdź ręcznie przez kreator; naciśnij Ctrl+C, aby zapisać plik.')
        while True:
            windows = capture_windows(config)
            listener.set_process_ids(item['pid'] for item in windows)
            record_clicks([*previous_windows, *windows])
            if windows:
                if waiting:
                    report('Znaleziono widoczne okna Płatnika.')
                    waiting = False
                signature = json.dumps(windows, ensure_ascii=False, sort_keys=True)
                if signature not in seen:
                    seen.add(signature)
                    bundle['captures'].append({
                        'captured_at': datetime.now().astimezone().isoformat(timespec='seconds'),
                        'windows': windows,
                    })
                    write_bundle(path, bundle)
                    report(f'Zapisano stan {len(bundle["captures"])} ({len(windows)} okien Płatnika).')
                previous_windows = windows
            elif not waiting:
                report('Brak widocznych okien Płatnika; nadal oczekuję na kolejne kroki.')
                waiting = True
            sleep(poll_seconds)
    except KeyboardInterrupt:
        interrupted = True
    except Exception as error:
        if bundle['captures'] or bundle['clicks']:
            report(f'Zapisano częściową diagnostykę: {path} ({type(error).__name__}).')
        raise
    finally:
        listener.close()
        listener.set_process_ids(())
        record_clicks(previous_windows)
        if interrupted or bundle['captures'] or bundle['clicks'] or bundle['click_errors']:
            write_bundle(path, bundle)
    if interrupted:
        report(f'Plik diagnostyczny: {path} (stany: {len(bundle["captures"])}, '
               f'kliknięcia: {len(bundle["clicks"])}).')
    return path, len(bundle['captures']), len(bundle['clicks'])
