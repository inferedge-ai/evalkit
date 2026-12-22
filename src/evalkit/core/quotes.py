from __future__ import annotations

import re

_LETTER_ESCAPE = re.compile(r"\\+u([0-9a-fA-F]{4})")
_SPACE_ESCAPE = re.compile(r"\\+[nrt]")
_SIGN_ESCAPE = re.compile(r"\\+([\"'/\\])")
_MARKUP = re.compile(r"[*`|_#]")
_SAME = str.maketrans({"“": '"', "”": '"', "‘": "'", "’": "'", "–": "-", "—": "-", "−": "-"})
_ELLIPSIS = re.compile(r"\.{3,}|…")
_JSON_FIELD = re.compile(r"\"\s*:")
_JSON_BREAK = re.compile(r"(?<=[\"\d\w])\s*[,{}\[\]]+\s*(?=\"|$)|[{}\[\]]")
_AROUND = "\"'"


def _unescaped(text: str) -> str:
    text = _LETTER_ESCAPE.sub(lambda found: chr(int(found.group(1), 16)), text)
    return _SIGN_ESCAPE.sub(r"\1", _SPACE_ESCAPE.sub(" ", text)).translate(_SAME)


def normal_text(text: str) -> str:
    return "".join(_MARKUP.sub("", _unescaped(text)).split()).casefold()


def _in_order(pieces: list[str], haystack: str) -> bool:
    at = 0
    for piece in pieces:
        found = haystack.find(piece, at)
        if found == -1:
            return False
        at = found + len(piece)
    return bool(pieces)


def quote_found(quote: str, text: str) -> bool:
    haystack = normal_text(_ELLIPSIS.sub("", text))
    pieces = [p for part in _ELLIPSIS.split(quote) if (p := normal_text(part).strip(_AROUND))]
    if _in_order(pieces, haystack):
        return True
    plain = _unescaped(quote)
    if not _JSON_FIELD.search(plain):
        return False
    fields = [f for part in _JSON_BREAK.split(plain) if (f := normal_text(part).strip(","))]
    return _in_order(fields, haystack)
