"""Locate labels in owner-drawn Płatnik menus on the local Windows desktop."""
from itertools import groupby
from pathlib import Path
import re
import unicodedata

from app.integrations.platnik.gui_evidence import ReadError


def _words(value):
    folded = unicodedata.normalize('NFKD', value.casefold().replace('ł', 'l'))
    return re.findall(r'[a-z0-9]+', folded.encode('ascii', 'ignore').decode('ascii'))


def caption_points(lines, captions, *, entire_line):
    expected = [_words(caption) for caption in captions]
    for line in lines:
        tokens = [(token, rect) for value, rect in line for token in _words(value)]
        words = [word for word, _ in tokens]
        for caption in expected:
            starts = range(len(words) - len(caption) + 1) if not entire_line else (0,)
            for start in starts:
                if words[start:start + len(caption)] != caption or (entire_line and words != caption):
                    continue
                left, top, width, height = tokens[start][1]
                yield round(left + width / 2), round(top + height / 2)


def menu_ocr():
    try:
        from tesserocr import PSM, PyTessBaseAPI

        data = Path(__file__).resolve().parents[3] / 'docs' / 'platnik' / 'tessdata'
        return PyTessBaseAPI(path=str(data), lang='pol', psm=PSM.SPARSE_TEXT)
    except (ImportError, OSError, RuntimeError) as error:
        raise ReadError('ScreenUnavailable', detail='W tej instalacji Biuro brakuje składnika rozpoznawania menu Płatnika.') from error


def _capture_lines(bounds, engine):
    from PIL import Image, ImageGrab
    from tesserocr import RIL

    scale = 2
    with ImageGrab.grab(bbox=bounds, all_screens=True) as image, image.convert('L') as grayscale:
        with grayscale.resize((image.width * scale, image.height * scale), Image.Resampling.BICUBIC) as enlarged:
            max_x, max_y = enlarged.size
            engine.SetImage(enlarged)
            engine.SetSourceResolution(192)
            engine.Recognize(timeout=4000)
    lines = []
    iterator = engine.GetIterator()
    while iterator is not None and not iterator.Empty(RIL.WORD):
        if not lines or iterator.IsAtBeginningOf(RIL.TEXTLINE):
            lines.append([])
        try:
            box = iterator.BoundingBox(RIL.WORD)
            if box:
                x, y, right, bottom = box
                if 0 <= x < right <= max_x and 0 <= y < bottom <= max_y:
                    if word := iterator.GetUTF8Text(RIL.WORD):
                        lines[-1].append((word, (x, y, right - x, bottom - y)))
        except (RuntimeError, ValueError):
            pass  # The OCR provider can report an invalid word rectangle during a redraw.
        if not iterator.Next(RIL.WORD):
            break
    return lines, scale


def control_has_point(control, point, *, for_read=False):
    import win32gui
    live = win32gui.WindowFromPoint(point)
    if not live:
        return False
    if live == control.handle or win32gui.IsChild(control.handle, live):
        return True
    # WindowFromPoint skips disabled controls, including the read-only text in
    # TfKomunikatBox. Its visible ancestor may own those pixels during OCR.
    return (for_read and not win32gui.IsWindowEnabled(control.handle)
            and win32gui.IsChild(live, control.handle))


def foreground_is(pid):
    import win32gui
    import win32process

    foreground = win32gui.GetForegroundWindow()
    return bool(foreground and win32process.GetWindowThreadProcessId(foreground)[1] == pid)


def foreground_owns_control(handle, *, menu_popup=False):
    import win32gui

    foreground = win32gui.GetForegroundWindow()
    root = win32gui.GetAncestor(handle, 2)  # GA_ROOT
    if not foreground or not root or not win32gui.IsWindowEnabled(root):
        return False
    if foreground == root:
        return True
    if menu_popup:
        owner = win32gui.GetAncestor(root, 3)  # GA_ROOTOWNER
        return bool(owner and owner == win32gui.GetAncestor(foreground, 3)
                    and win32gui.IsWindowEnabled(foreground))
    return False


def keyboard_focus_within(handle):
    from ctypes import byref, sizeof

    import win32gui
    from pywinauto.win32functions import GetGUIThreadInfo
    from pywinauto.win32structures import GUITHREADINFO

    info = GUITHREADINFO()
    info.cbSize = sizeof(info)
    if not GetGUIThreadInfo(0, byref(info)) or not info.hwndFocus:
        return False
    return info.hwndFocus == handle or bool(win32gui.IsChild(handle, info.hwndFocus))


def read_control(control, engine, *, numeric=False):
    import win32gui

    if not foreground_is(control.process_id()) or not win32gui.IsWindowVisible(control.handle):
        return []
    left, top, right, bottom = bounds = win32gui.GetWindowRect(control.handle)
    if not (12 <= right - left <= 4096 and 10 <= bottom - top <= 1200):
        return []
    probes = ((x, y) for x in (left + 4, (left + right) // 2, right - 5)
              for y in (top + 4, (top + bottom) // 2, bottom - 5))
    if not all(control_has_point(control, point, for_read=True) for point in probes):
        return []
    if numeric:
        from tesserocr import PSM

        previous_mode = engine.GetPageSegMode()
        previous_whitelist = engine.GetVariableAsString('tessedit_char_whitelist') or ''
        engine.SetPageSegMode(PSM.SINGLE_LINE)
        engine.SetVariable('tessedit_char_whitelist', '0123456789-')
    try:
        lines, scale = _capture_lines(bounds, engine)
    except (RuntimeError, ValueError):
        return []
    finally:
        if numeric:
            engine.SetPageSegMode(previous_mode)
            engine.SetVariable('tessedit_char_whitelist', previous_whitelist)
    return [[(word, (left + x // scale, top + y // scale, max(1, w // scale), max(1, h // scale)))
             for word, (x, y, w, h) in line] for line in lines]


def selected_row_point(grid):
    """Locate one highlighted row in an active, owner-drawn Win32 grid."""
    import win32api
    import win32con
    import win32gui
    from PIL import ImageGrab

    if not foreground_owns_control(grid.handle) or not win32gui.IsWindowVisible(grid.handle):
        return None
    left, top, right, bottom = win32gui.GetWindowRect(grid.handle)
    width = right - left
    if not (64 <= width <= 4096 and 20 <= bottom - top <= 1200):
        return None
    # Sample across the first part of the row so foreground text cannot hide
    # the system highlight color at any one sample position.
    start = left + width // 8
    samples = (0, width // 8, width // 4)
    colorref = win32api.GetSysColor(win32con.COLOR_HIGHLIGHT)
    highlight = tuple((colorref >> shift) & 255 for shift in (0, 8, 16))
    try:
        image = ImageGrab.grab(bbox=(start, top, start + samples[-1] + 1, bottom), all_screens=True)
    except OSError:
        return None
    with image:
        pixels = image.load()
        highlighted = (sum(pixels[x, y][:3] == highlight for x in samples) >= 2 for y in range(image.height))
        y = top
        points = []
        for selected, band in groupby(highlighted):
            height = sum(1 for _ in band)
            if selected and height >= 4:
                points.append((start, y + height // 2))
            y += height
    return points[0] if len(points) == 1 and control_has_point(grid, points[0]) else None


def click_on_control(control, point, *, double=False):
    from pywinauto import mouse

    menu_popup = control.element_info.class_name in ('TdxBarSubMenuControl', '#32768')
    if (not foreground_is(control.process_id()) or not foreground_owns_control(control.handle, menu_popup=menu_popup)
            or not control_has_point(control, point)):
        raise ReadError('ScreenUnavailable', detail='Płatnik stracił fokus przed kliknięciem.')
    action = mouse.double_click if double else mouse.click
    action(coords=point)


def click_caption(pid, controls, captions, *, entire_line=True):
    matches = {}
    with menu_ocr() as engine:
        for control in controls:
            if control.process_id() != pid:
                continue
            for point in caption_points(read_control(control, engine), captions, entire_line=entire_line):
                if control_has_point(control, point):
                    matches[(control.handle, point)] = control
    if len(matches) != 1:
        return False
    (_, point), control = matches.popitem()
    click_on_control(control, point)
    return True
