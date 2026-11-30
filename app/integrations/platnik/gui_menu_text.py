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


def click_caption(pid, controls, captions, *, entire_line=True):
    import win32gui
    import win32process
    from pywinauto.mouse import click

    def hits(handle, point):
        live = win32gui.WindowFromPoint(point)
        return live == handle or bool(live and win32gui.IsChild(handle, live))

    def is_foreground():
        foreground = win32gui.GetForegroundWindow()
        return bool(foreground and win32process.GetWindowThreadProcessId(foreground)[1] == pid)

    matches = set()
    with menu_ocr() as engine:
        for control in controls:
            handle = control.handle
            if control.process_id() != pid or not is_foreground() or not win32gui.IsWindowVisible(handle):
                continue
            bounds = win32gui.GetWindowRect(handle)
            left, top, right, bottom = bounds
            if not (12 <= right - left <= 4096 and 10 <= bottom - top <= 1200):
                continue
            probes = ((x, y) for x in (left + 4, (left + right) // 2, right - 5)
                      for y in (top + 4, (top + bottom) // 2, bottom - 5))
            if not all(hits(handle, point) for point in probes):
                continue
            lines, scale = _capture_lines(bounds, engine)
            for x, y in caption_points(lines, captions, entire_line=entire_line):
                point = left + x // scale, top + y // scale
                if hits(handle, point):
                    matches.add((handle, point))
    if len(matches) != 1:
        return False
    handle, point = matches.pop()
    if not is_foreground() or not hits(handle, point):
        raise ReadError('ScreenUnavailable', detail='Płatnik stracił fokus podczas obsługi menu.')
    click(coords=point)
    return True
