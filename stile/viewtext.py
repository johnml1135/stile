"""Text for a terminal: everything `stile view` draws is untrusted (transcripts, tab names, file contents), so it is
stripped of escape and control sequences and measured in terminal cells."""
from __future__ import annotations

import re
import unicodedata

_ESCAPES = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x9b[0-?]*[ -/]*[@-~]"  # CSI
                      r"|\x1b[\]P^_X][^\x07\x1b]*(?:\x07|\x1b\\)?"  # OSC, DCS and other strings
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


def wrap(text: str, width: int) -> list[str]:
    """Clean text as display lines of at most `width` cells, broken at a space where one is in the second half."""
    out: list[str] = []
    width = max(width, 2)
    for line in clean(text).split("\n"):
        while width_of(line) > width:
            head = clip(line, width)
            cut = head.rfind(" ")
            if cut > width // 2:
                head = head[:cut]
                line = line[cut + 1:]
            else:
                line = line[len(head):]
            out.append(head)
        out.append(line)
    return out
