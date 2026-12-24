from __future__ import annotations

import re
from dataclasses import dataclass

_LETTER_ESCAPE = re.compile(r"\\+u([0-9a-fA-F]{4})")
_SPACE_ESCAPE = re.compile(r"\\+[nrt]")
_SIGN_ESCAPE = re.compile(r"\\+([\"'/\\])")
_MARKUP = re.compile(r"[*`|_#]")
_SAME = str.maketrans({"“": '"', "”": '"', "‘": "'", "’": "'", "–": "-", "—": "-", "−": "-"})
_ELLIPSIS = re.compile(r"\.{3,}|…")
_JSON_FIELD = re.compile(r"\"\s*:")
_JSON_BREAK = re.compile(r"(?<=[\"\d\w])\s*[,{}\[\]]+\s*(?=\"|$)|[{}\[\]]")
_AROUND = "\"', "


def _unescaped(text: str) -> str:
    text = _LETTER_ESCAPE.sub(lambda found: chr(int(found.group(1), 16)), text)
    return _SIGN_ESCAPE.sub(r"\1", _SPACE_ESCAPE.sub(" ", text)).translate(_SAME)


@dataclass(frozen=True)
class PlainText:
    text: str
    gaps: frozenset[int]


def plain_text(text: str) -> PlainText:
    words = _MARKUP.sub(" ", _unescaped(_ELLIPSIS.sub(" ", text))).casefold().split()
    gaps, length = set(), 0
    for word in words:
        gaps.add(length)
        length += len(word)
    return PlainText("".join(words), frozenset(gaps))


def _runs_on(text: PlainText, at: int) -> bool:
    before, after = text.text[max(0, at - 2) : at], text.text[at : at + 2]
    if at in text.gaps or not before or not after:
        return False
    if before[-1].isdigit():
        if after[0].isdigit():
            return True
        return after[0] in ".," and after[1:].isdigit() and at + 1 not in text.gaps
    return (
        after[0].isdigit()
        and before[-1] in ".,"
        and before[:-1].isdigit()
        and at - 1 not in text.gaps
    )


def _same_numbers(piece: PlainText, text: PlainText, start: int) -> bool:
    end = start + len(piece.text)
    if _runs_on(text, start) or _runs_on(text, end):
        return False
    return all(
        (i in piece.gaps) == (start + i in text.gaps)
        for i in range(1, len(piece.text))
        if piece.text[i - 1].isdigit() and piece.text[i].isdigit()
    )


def _find(piece: PlainText, text: PlainText, at: int) -> int:
    found = text.text.find(piece.text, at)
    while found != -1 and not _same_numbers(piece, text, found):
        found = text.text.find(piece.text, found + 1)
    return found


def _in_order(parts: list[str], text: PlainText) -> bool:
    at, seen = 0, False
    for piece in (plain_text(part.strip(_AROUND)) for part in parts):
        if not piece.text:
            continue
        found = _find(piece, text, at)
        if found == -1:
            return False
        at, seen = found + len(piece.text), True
    return seen


def quote_in(quote: str, text: PlainText) -> bool:
    plain = _unescaped(quote)
    if _in_order(_ELLIPSIS.split(plain), text):
        return True
    return bool(_JSON_FIELD.search(plain)) and _in_order(_JSON_BREAK.split(plain), text)


def quote_found(quote: str, text: str) -> bool:
    return quote_in(quote, plain_text(text))
