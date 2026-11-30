"""Locate labels in owner-drawn Płatnik menus on the local Windows desktop."""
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
            engine.SetImage(enlarged)
            engine.SetSourceResolution(192)
            engine.Recognize(timeout=4000)
    lines = []
    iterator = engine.GetIterator()
    while iterator is not None and not iterator.Empty(RIL.WORD):
        if not lines or iterator.IsAtBeginningOf(RIL.TEXTLINE):
            lines.append([])
        x, y, right, bottom = iterator.BoundingBox(RIL.WORD)
        lines[-1].append((iterator.GetUTF8Text(RIL.WORD), (x, y, right - x, bottom - y)))
        if not iterator.Next(RIL.WORD):
            break
    return lines, scale


def control_has_point(control, point):
    import win32gui
    live = win32gui.WindowFromPoint(point)
    return live == control.handle or bool(live and win32gui.IsChild(control.handle, live))


def foreground_is(pid):
    import win32gui
    import win32process

    foreground = win32gui.GetForegroundWindow()
    return bool(foreground and win32process.GetWindowThreadProcessId(foreground)[1] == pid)


def read_control(control, engine):
    import win32gui

    if not foreground_is(control.process_id()) or not win32gui.IsWindowVisible(control.handle):
        return []
    left, top, right, bottom = bounds = win32gui.GetWindowRect(control.handle)
    if not (12 <= right - left <= 4096 and 10 <= bottom - top <= 1200):
        return []
    probes = ((x, y) for x in (left + 4, (left + right) // 2, right - 5)
              for y in (top + 4, (top + bottom) // 2, bottom - 5))
    if not all(control_has_point(control, point) for point in probes):
        return []
    lines, scale = _capture_lines(bounds, engine)
    return [[(word, (left + x // scale, top + y // scale, max(1, w // scale), max(1, h // scale)))
             for word, (x, y, w, h) in line] for line in lines]


def click_on_control(control, point, *, double=False):
    from pywinauto import mouse

    if not foreground_is(control.process_id()) or not control_has_point(control, point):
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
