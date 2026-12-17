"""The polling refusal: a foreground Bash or PowerShell command that waits by polling is refused.

A waiting model costs a full turn each time. The refusal names the cheaper way: one command that ends when the work
ends, run in the background, then end the turn. The check is deliberately shallow and fails open: it strips heredoc
bodies, quoted text and comment lines (a script being written to a file is not a wait), then looks for a loop keyword
followed by a `sleep`, or a single `sleep` of 60 s or more, in command position. Anything it cannot read is allowed.
"""
from __future__ import annotations

import re

LONG_SLEEP_S = 60.0

MESSAGE = ("stile: refused [G-POLL] a foreground command that waits by polling (a loop with `sleep`, or `sleep` of "
           f"{LONG_SLEEP_S:g} s or more) costs a model turn per check. Use: run one command that ends when the work "
           "ends (for example `stile run ...`, `gh pr checks <n> --watch`, or a script that waits itself) with "
           "run_in_background, then end your turn; its exit wakes you.")

_HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][\w]*)\1[^\n]*\n.*?^\s*\2[ \t]*$", re.S | re.M)
_HERESTRING_PS = re.compile(r"@(['\"]).*?^\1@", re.S | re.M)
_QUOTED = re.compile(r"'[^']*'|\"(?:\\.|[^\"\\])*\"")
_COMMENT = re.compile(r"^\s*#.*$", re.M)
_START = r"(?:^|[;&|(){}\n]|\bdo\b|\bthen\b|\belse\b)\s*"
_LOOP = re.compile(_START + r"(?:while|until|for|foreach)\b")
_SLEEP = re.compile(_START + r"(?:start-sleep|sleep)\b([^;&|\n)}]*)", re.I)
_UNIT = {"": 1.0, "s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}


def _clean(text: str) -> str:
    text = _HEREDOC.sub(" ", text)
    text = _HERESTRING_PS.sub(" ", text)
    text = _QUOTED.sub('""', text)
    return _COMMENT.sub("", text)


def _seconds(args: str) -> float | None:
    """Seconds named by a sleep's arguments; None when unreadable (fail open), inf for `infinity`."""
    words = args.split()
    total, seen = 0.0, False
    ms = False
    i = 0
    while i < len(words):
        w = words[i].lower()
        if w in ("-seconds", "-s", "-milliseconds", "-m", "-ms") and i + 1 < len(words):
            ms = w in ("-milliseconds", "-m", "-ms")
            w = words[i + 1].lower()
            i += 1
        elif w.startswith("-"):
            i += 1
            continue
        if w == "infinity":
            return float("inf")
        m = re.fullmatch(r"(\d+(?:\.\d+)?)([smhd]?)", w)
        if not m:
            return None
        v = float(m.group(1)) * _UNIT[m.group(2)]
        total += v / 1000 if ms else v
        seen = True
        i += 1
    return total if seen else None


_DONE = re.compile(r"(?:^|[;&|(){}\n])\s*done\b")


def _sleep_in_loop(text: str, sleeps: list[re.Match]) -> bool:
    """True when a sleep sits between a loop keyword and its matching `done` (a loop with no `done` runs to the end)."""
    events = sorted([(m.end(), "open") for m in _LOOP.finditer(text)] + [(m.start(), "done") for m in _DONE.finditer(text)])
    for i, (start, kind) in enumerate(events):
        if kind != "open":
            continue
        depth, end = 1, len(text)
        for pos, k in events[i + 1:]:
            depth += 1 if k == "open" else -1
            if depth == 0:
                end = pos
                break
        if any(start <= m.start() < end for m in sleeps):
            return True
    return False


def polls(command: str) -> bool:
    """True when `command` (run in the foreground) waits by polling."""
    try:
        text = _clean(command)
        sleeps = list(_SLEEP.finditer(text))
        if not sleeps:
            return False
        if _sleep_in_loop(text, sleeps):
            return True
        return any((s := _seconds(m.group(1))) is not None and s >= LONG_SLEEP_S for m in sleeps)
    except Exception:  # noqa: BLE001 - fail open
        return False
