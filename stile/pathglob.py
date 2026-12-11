"""Git-style path globs, shared by follow-main's `ignore_paths` and the manifest's `[worktree] keep` / `clean`."""
from __future__ import annotations

import re


def glob_re(pat: str) -> "re.Pattern[str]":
    """A git-style glob: `*` and `?` stay inside a folder, `**/` is zero or more folders, a trailing `/**` is everything below."""
    out, i = "", 0
    while i < len(pat):
        c = pat[i]
        if pat.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
        elif pat.startswith("**", i):
            out += ".*"
            i += 2
        elif c == "*":
            out += "[^/]*"
            i += 1
        elif c == "?":
            out += "[^/]"
            i += 1
        else:
            out += re.escape(c)
            i += 1
    return re.compile(out + r"\Z")


def problem(pat: str) -> str | None:
    """Why `pat` is not a usable glob (None when it is): the same shape rules as `[seed] ignore_paths`, plus no negation
    and no `..`. A pattern is repo-relative and "/" separated."""
    if not pat.strip("*/"):
        return "must name a path, not be empty or only `*` and `/`"
    if re.search(r"[\[\]{}\\]", pat):
        return "may use only `*`, `?` and `**` as wildcards (no `[..]`, `{..}` or backslash)"
    if pat != pat.strip():
        return "has leading or trailing whitespace, so it would never match"
    if pat.startswith("/"):
        return "must be relative to the repo root (no leading `/`; a pattern with no `/` matches at any depth)"
    if pat.startswith("!"):
        return "cannot negate (no leading `!`); list what to match"
    parts = pat.rstrip("/").split("/")
    if ".." in parts:
        return "cannot contain a `..` component"
    if "." in parts:
        return "cannot contain a `.` component (write `x`, not `./x`)"
    if "" in parts:
        return "cannot contain an empty component (`//`)"
    return None


class Matcher:
    """A list of globs, gitignore style: a pattern with no `/` (other than a trailing one) matches a name at any depth; one
    with a `/` is anchored at the repo root; a trailing `/` means a directory. A path matches when the pattern matches
    it or any directory above it."""

    def __init__(self, patterns: tuple[str, ...], ignore_case: bool = False):
        self.patterns = patterns
        flags = re.IGNORECASE if ignore_case else 0
        self._rx = []
        for pat in patterns:
            body = pat.rstrip("/")
            anchored = "/" in body
            rx = glob_re(body.lstrip("/") if anchored else "**/" + body)
            self._rx.append((pat, re.compile(rx.pattern, flags), pat.endswith("/")))

    def __bool__(self) -> bool:
        return bool(self._rx)

    def match(self, rel: str, is_dir: bool = False) -> str | None:
        """The first pattern that matches `rel` (relative, "/" separated, a trailing "/" ignored) or a directory above it."""
        parts = rel.rstrip("/").split("/")
        for i in range(1, len(parts) + 1):
            here = "/".join(parts[:i])
            dir_here = i < len(parts) or is_dir
            for pat, rx, dir_only in self._rx:
                if (dir_here or not dir_only) and rx.match(here):
                    return pat
        return None
