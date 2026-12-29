"""Safely render user-supplied plain text in Qt tooltips."""
from html import escape


def plain_tooltip(text: str) -> str:
    if "<" not in text:
        return text
    return "<qt>" + "<br>".join(escape(text).splitlines()) + "</qt>"
