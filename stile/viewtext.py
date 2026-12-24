"""Text for a terminal: everything `stile view` draws is untrusted (transcripts, tab names, file contents), so it is
stripped of escape and control sequences and measured in terminal cells."""
from __future__ import annotations

import re
import unicodedata

_ESCAPES = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x9b[0-?]*[ -/]*[@-~]"  # CSI
                      r"|\x1b[\]P^_X][^\x07\x1b\n]*(?:\x07|\x1b\\)?"  # OSC, DCS and other strings; an unterminated one ends with its line
                      r"|\x1b[ -/]*[0-~]?")
# C0 and C1 controls but newline and tab; invisible and direction-changing format characters; lone surrogates
_CONTROLS = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2060-\u2069\ufeff\ud800-\udfff]")


def clean(text) -> str:
    """`text` without escape or control sequences; newlines stay, tabs become spaces."""
    text = str(text).replace("\r\n", "\n")
    return _CONTROLS.sub("", _ESCAPES.sub("", text)).replace("\t", "    ")


def one_line(text, limit: int = 300) -> str:
    text = " ".join(clean(text).split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _cells(c: str) -> int:
    if unicodedata.category(c) in ("Mn", "Me", "Cf"):
        return 0
    return 2 if unicodedata.east_asian_width(c) in "WF" else 1


def width_of(text: str) -> int:
    return len(text) if text.isascii() else sum(map(_cells, text))


def clip(text: str, width: int) -> str:
    """The start of one clean line that fits `width` cells."""
    if text.isascii():
        return text[:max(width, 0)]
    used = 0
    for i, c in enumerate(text):
        used += _cells(c)
        if used > width:
            return text[:i]
    return text


def pad(text: str, width: int) -> str:
    text = clip(text, width)
    return text + " " * (width - width_of(text))


PIECE = 2000  # a longer line is handled in pieces of this size, so drawing costs what is on screen, not what is off it


def pieces(text) -> list[str]:
    """Clean text as lines of at most PIECE characters, a longer one split at a space where one is in the second half."""
    out: list[str] = []
    for line in clean(text).split("\n"):
        start = 0
        while len(line) - start > PIECE:
            cut = line.rfind(" ", start + PIECE // 2, start + PIECE)
            end = cut if cut >= 0 else start + PIECE
            out.append(line[start:end])
            start = end + (cut >= 0)
        out.append(line[start:] if start else line)
    return out


def wrap_piece(line: str, width: int) -> list[str]:
    """One clean line as display lines of at most `width` cells, broken at a space where one is in the second half. Walks
    the line once: the cost is its length, however many display lines come of it."""
    width = max(width, 2)
    out: list[str] = []
    start, n, narrow = 0, len(line), line.isascii()
    while True:
        if narrow:
            end = min(start + width, n)
        else:
            end, used = start, 0
            while end < n and used + (cells := _cells(line[end])) <= width:
                used += cells
                end += 1
            end = end if end > start else min(start + 1, n)  # a character wider than the screen still moves on
        if end >= n:
            out.append(line[start:])
            return out
        cut = line.rfind(" ", start + width // 2 + 1, end)
        out.append(line[start:cut if cut >= 0 else end])
        start = cut + 1 if cut >= 0 else end


def wrap(text: str, width: int) -> list[str]:
    """Clean text as display lines of at most `width` cells."""
    return [w for piece in pieces(text) for w in wrap_piece(piece, width)]
