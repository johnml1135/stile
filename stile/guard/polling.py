"""The polling refusal: a foreground Bash or PowerShell command that waits by polling is refused.

A waiting model costs a full turn each time. The refusal names the cheaper way: one command that ends when the work
ends, run in the background, then end the turn. The check is deliberately shallow and fails open: it strips heredoc
bodies, quoted text and comment lines (a script being written to a file is not a wait), then looks for a loop keyword
followed by a `sleep`, or a single `sleep` of 60 s or more, in command position. Anything it cannot read is allowed.
"""
from __future__ import annotations

import re

LONG_SLEEP_S = 60.0

RULE_ID = "G-POLL"
MESSAGE = ("stile: [G-POLL] Not a blocker: go on with the work. Polling in the foreground (a `sleep` loop, or "
           f"`sleep` of {LONG_SLEEP_S:g} s or more) costs a turn per check. Start the command that ends when the work "
           "ends (for example `stile run ...`, `gh pr checks <n> --watch`) with run_in_background, not `&` or "
           "`nohup`, then end your turn; its exit wakes you.")
AGY_MESSAGE = ("stile: [G-POLL] Not a blocker: go on with the work. Polling in the foreground (a `sleep` loop, or "
               f"`sleep` of {LONG_SLEEP_S:g} s or more) costs a turn per check. Start the command that ends when the work "
               "ends (for example `stile run ...`, `gh pr checks <n> --watch`) with WaitMsBeforeAsync: 500 (or use "
               "`schedule` for a timer), not `&` or `nohup`, then end your turn; its exit wakes you.")


def message(fmt: str = "claude") -> str:
    return AGY_MESSAGE if fmt == "agy" else MESSAGE

_HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][\w]*)\1[^\n]*\n.*?^\s*\2[ \t]*$", re.S | re.M)
_HERESTRING_PS = re.compile(r"@(['\"]).*?^\1@", re.S | re.M)
_QUOTED = re.compile(r"'[^']*'|\"(?:\\.|[^\"\\])*\"")
_COMMENT = re.compile(r"(?:^|(?<=\s))#.*$", re.M)
_START = r"(?:^|[;&|(){}\n]|\bdo\b|\bthen\b|\belse\b)\s*"
# prefixes that still run the sleep: timeout N, time, sudo, nohup, env [VAR=x]
_PREFIX = r"(?:(?:timeout(?:\s+-\S+)*\s+\S+|time|sudo|nohup|env(?:\s+\w+=\S*)*)\s+)*"
_LOOP = re.compile(_START + r"(while|until|for|foreach)\b")
_SLEEP = re.compile(_START + _PREFIX + r"(?:start-sleep|sleep)(?=\s|$)([^;&|\n)}]*)", re.I)
_UNIT = {"": 1.0, "s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}
_FOR_HEADER = re.compile(r"\s+\w+\s+in\s+(.*?)\s*(?:;|\n)\s*do\b", re.S)
_SEQ = re.compile(r"\$\(\s*seq\s+(-?\d+)(?:\s+(-?\d+))?(?:\s+(-?\d+))?\s*\)$")
_BRACE = re.compile(r"\{(-?\d+)\.\.(-?\d+)(?:\.\.(-?\d+))?\}$")


def _clean(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _HEREDOC.sub(" ", text)
    text = _HERESTRING_PS.sub(" ", text)
    text = _QUOTED.sub('""', text)
    return _COMMENT.sub("", text)


def _rounds(items: str) -> int | None:
    """How many times a `for` list runs: a literal word list, {a..b} or $(seq ...); None when it cannot be read."""
    items = items.strip()
    if not items:
        return None
    m = _SEQ.fullmatch(items)
    if m:
        nums = [int(x) for x in m.groups() if x is not None]
        first, step, last = (1, 1, nums[0]) if len(nums) == 1 else (nums[0], 1, nums[1]) if len(nums) == 2 \
            else (nums[0], nums[1], nums[2])
        return 0 if step == 0 else max(0, (last - first) // step + 1)
    m = _BRACE.fullmatch(items)
    if m:
        first, last = int(m.group(1)), int(m.group(2))
        step = abs(int(m.group(3))) if m.group(3) else 1
        return 0 if step == 0 else abs(last - first) // step + 1
    if re.search(r"[$`*?\[\](){}<>\\]", items):
        return None
    return len(items.split())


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
    """True when a sleep sits in a loop that may wait a minute or more. A `for` over a readable list whose rounds times
    its sleeps stay under the limit is a bounded retry and is allowed; `while`, `until`, unreadable counts and sleeps,
    and nested loops with a sleep are not."""
    loops = list(_LOOP.finditer(text))
    events = sorted([(m.end(), "open", i) for i, m in enumerate(loops)]
                    + [(m.start(), "done", -1) for m in _DONE.finditer(text)])
    for n, (start, kind, idx) in enumerate(events):
        if kind != "open":
            continue
        depth, end, nested = 1, len(text), False
        for pos, k, _ in events[n + 1:]:
            depth += 1 if k == "open" else -1
            if k == "open":
                nested = True
            if depth == 0:
                end = pos
                break
        inside = [m for m in sleeps if start <= m.start() < end]
        if not inside:
            continue
        if loops[idx].group(1).lower() != "for" or nested:
            return True
        header = _FOR_HEADER.match(text, start)
        rounds = _rounds(header.group(1)) if header else None
        secs = [_seconds(m.group(1)) for m in inside]
        if rounds is None or any(x is None for x in secs) or rounds * sum(secs) >= LONG_SLEEP_S:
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
