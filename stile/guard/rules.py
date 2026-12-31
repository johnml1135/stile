"""Guard rules: command parsing, the match forms and the lazy git facts (spec 4.6.1 and 4.6.2).

Scope (controller ruling): the guardrails catch honest agent mistakes and the common wrappers. Deliberate evasion is out
of scope; the git shim and the Codex rules are the backstops. Evasion forms beyond those handled here are accepted gaps
unless they are common in normal agent output.

A call is matched per simple command. Text from Claude's Bash tool (sh on L, Git Bash on W) goes through a small POSIX
shell tokenizer: it splits on `;`, `&&`, `||`, `|`, `&` and newlines, keeps quoted text whole (remembering that it was
quoted), consumes heredoc bodies as data, and parses `( )`, `$(...)`, backticks and `<(...)` into nested scopes. PowerShell
text is tokenised on whitespace with its quote forms, here-strings, `( )`, `$( )` and `@( )`. Shell wrappers (`bash -c`,
`pwsh -Command` or `-EncodedCommand`, `cmd /c`, `eval`, `Invoke-Expression`, `xargs`, `env`, `sudo`) are unwrapped and
their commands matched too. Text that does not parse (outer, or an inner script past the depth limit) is matched on its
raw form against the `regex` and `reads` rules only. Anything uncertain (an unresolvable path,
a git failure) answers "no match": the guard fails open.

Accepted gap: git aliases (`git ci`, `git -c alias.x=commit x`) are expanded inside git, so the hook sees only the alias
name. The shim sees git's real argv only for the alias too; spec 4.6 notes the gap.
"""
from __future__ import annotations

import fnmatch
import glob
import itertools
import ntpath
import os
import posixpath
import base64
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .. import gitx
from ..machine import Match, Rule, _derive_enforcers
from ..placement import other

if TYPE_CHECKING:
    from ..machine import Machine, Placement
    from .decide import Call


def derive_enforcers(match: Match) -> tuple[str, ...]:
    """Spec 4.6.2: the intersection of what each field allows (the one implementation lives in machine.py)."""
    return _derive_enforcers(match)


# ---------------------------------------------------------------- parsed forms

class Unparseable(Exception):
    pass


class W(str):
    """A parsed word. `quoted` is True when any part of it was quoted."""
    quoted = False


def _w(text: str, quoted: bool) -> W:
    w = W(text)
    if quoted:
        w.quoted = True
    return w


@dataclass
class Cmd:
    words: list[W]
    redirects: list[W] = field(default_factory=list)  # redirection targets: not argv, but files the command reads


@dataclass
class Scope:
    items: list  # Cmd | Scope
    isolated: bool  # a subshell: a cd inside does not leak out


def _is_pwd(scope: Scope) -> bool:
    """A substitution that is only `pwd`: the word stands for the working directory, as `$PWD` does."""
    return len(scope.items) == 1 and isinstance(scope.items[0], Cmd) and list(scope.items[0].words) == ["pwd"]


# ---------------------------------------------------------------- POSIX sh

_SH_BREAK = set(" \t\r\n;&|()<>")


class _Sh:
    """A POSIX shell tokenizer, enough for splitting and matching; not an interpreter."""

    def __init__(self, text: str) -> None:
        self.s, self.i, self.n = text, 0, len(text)
        self.heredocs: list[tuple[str, bool]] = []

    def peek(self, k: int = 0) -> str:
        j = self.i + k
        return self.s[j] if j < self.n else ""

    def parse(self, closer: bool = False) -> list:
        items: list = []
        cmd = Cmd([])
        subs: list = []  # substitution scopes of the current command, placed after it
        last_end = -1  # where the last word ended, to spot an fd number glued to a redirection (2>)

        def end_cmd() -> None:
            nonlocal cmd, subs
            if cmd.words or cmd.redirects:
                items.append(cmd)
            items.extend(subs)
            cmd, subs = Cmd([]), []

        while self.i < self.n:
            c = self.s[self.i]
            if c in " \t\r":
                self.i += 1
            elif c == "\\" and self.peek(1) == "\n":
                self.i += 2
            elif c == "\n":
                self.i += 1
                end_cmd()
                self.read_heredocs()
            elif c == "#":
                while self.i < self.n and self.s[self.i] != "\n":
                    self.i += 1
            elif c == ";":
                self.i += 1
                end_cmd()
            elif c == "&":
                if self.peek(1) == ">":  # &> and &>> redirect both streams
                    self.i += 3 if self.peek(2) == ">" else 2
                    self.target(cmd, subs)
                else:
                    self.i += 2 if self.peek(1) == "&" else 1
                    end_cmd()
            elif c == "|":
                self.i += 2 if self.peek(1) in "|&" else 1
                end_cmd()
            elif c == "(":
                self.i += 1
                end_cmd()
                items.append(Scope(self.parse(closer=True), isolated=True))
            elif c == ")":
                self.i += 1
                end_cmd()
                if closer:
                    return items
                # a stray ) (a case pattern): a separator
            elif c in "<>":
                if cmd.words and last_end == self.i and cmd.words[-1].isdigit():
                    cmd.words.pop()
                self.redirect(cmd, subs)
            else:
                w = self.word(subs)
                if w is not None:
                    cmd.words.append(w)
                    last_end = self.i
        if closer:
            raise Unparseable("an unclosed $( or (")
        end_cmd()
        return items

    def target(self, cmd: Cmd, subs: list) -> None:
        w = self.word(subs)
        if w is not None:
            cmd.redirects.append(w)

    def redirect(self, cmd: Cmd, subs: list) -> None:
        s = self.s
        if s.startswith("<<<", self.i):  # a here-string: data, not a file
            self.i += 3
            self.word(subs)
            return
        if s.startswith("<<", self.i):
            self.i += 2
            strip = self.peek() == "-"
            if strip:
                self.i += 1
            delim = self.word(subs)
            if not delim:
                raise Unparseable("a heredoc without a delimiter")
            self.heredocs.append((delim, strip))
            return
        if self.peek(1) == "(":  # <(...) or >(...): process substitution, an argument
            self.i += 2
            subs.append(Scope(self.parse(closer=True), isolated=True))
            return
        self.i += 1
        while self.peek() and self.peek() in (">", "|", "&"):
            self.i += 1
        if self.s[self.i - 1] == "&" and (self.peek().isdigit() or self.peek() == "-"):  # >&2, <&-
            while self.peek().isdigit() or self.peek() == "-":
                self.i += 1
            return
        self.target(cmd, subs)

    def read_heredocs(self) -> None:
        pending, self.heredocs = self.heredocs, []
        for delim, strip in pending:
            while self.i < self.n:
                j = self.s.find("\n", self.i)
                j = self.n if j < 0 else j
                line = self.s[self.i:j].rstrip("\r")
                self.i = min(j + 1, self.n)
                if (line.lstrip("\t") if strip else line) == delim:
                    break

    def word(self, subs: list) -> W | None:
        """Read one word after any blanks; None when an operator or the end comes first."""
        while self.peek() in (" ", "\t", "\r") and self.peek():
            self.i += 1
        out: list[str] = []
        started = quoted = False
        while self.i < self.n:
            c = self.s[self.i]
            if c in _SH_BREAK:
                break
            started = True
            if c == "'":
                j = self.s.find("'", self.i + 1)
                if j < 0:
                    raise Unparseable("an unterminated single quote")
                out.append(self.s[self.i + 1:j])
                self.i = j + 1
                quoted = True
            elif c == '"':
                out.append(self.dquote(subs))
                quoted = True
            elif c == "\\":
                if self.peek(1) == "\n":
                    self.i += 2
                else:
                    out.append(self.peek(1))
                    self.i += 2
            elif c == "`":
                out.append(self.backtick(subs))
            elif c == "$":
                if self.peek(1) in ("'", '"'):
                    quoted = True
                out.append(self.dollar(subs))
            else:
                out.append(c)
                self.i += 1
        return _w("".join(out), quoted) if started else None

    def dquote(self, subs: list) -> str:
        self.i += 1
        out: list[str] = []
        while self.i < self.n:
            c = self.s[self.i]
            if c == '"':
                self.i += 1
                return "".join(out)
            if c == "\\" and self.peek(1) in ('$', '`', '"', '\\', '\n'):
                if self.peek(1) != "\n":
                    out.append(self.peek(1))
                self.i += 2
            elif c == "$":
                out.append(self.dollar(subs))
            elif c == "`":
                out.append(self.backtick(subs))
            else:
                out.append(c)
                self.i += 1
        raise Unparseable("an unterminated double quote")

    def backtick(self, subs: list) -> str:
        self.i += 1
        inner: list[str] = []
        while self.i < self.n:
            c = self.s[self.i]
            if c == "`":
                self.i += 1
                scope = Scope(_Sh("".join(inner)).parse(), isolated=True)
                subs.append(scope)
                return "$PWD" if _is_pwd(scope) else "`...`"
            if c == "\\" and self.peek(1) in ("`", "\\", "$"):
                inner.append(self.peek(1))
                self.i += 2
            else:
                inner.append(c)
                self.i += 1
        raise Unparseable("an unterminated backtick")

    def dollar(self, subs: list) -> str:
        s = self.s
        if s.startswith("$((", self.i):
            return "$" + self.balanced("(", ")", self.i + 1)
        if s.startswith("$(", self.i):
            self.i += 2
            scope = Scope(self.parse(closer=True), isolated=True)
            subs.append(scope)
            return "$PWD" if _is_pwd(scope) else "$(...)"
        if s.startswith("${", self.i):
            return "$" + self.balanced("{", "}", self.i + 1)
        if s.startswith("$'", self.i):  # ANSI-C quoting
            j = self.i + 2
            out: list[str] = []
            while j < self.n and s[j] != "'":
                if s[j] == "\\" and j + 1 < self.n:
                    out.append(s[j + 1])
                    j += 2
                else:
                    out.append(s[j])
                    j += 1
            if j >= self.n:
                raise Unparseable("an unterminated $'")
            self.i = j + 1
            return "".join(out)
        if s.startswith('$"', self.i):
            self.i += 1
            return self.dquote(subs)
        self.i += 1
        return "$"

    def balanced(self, open_: str, close: str, start: int) -> str:
        depth, j = 0, start
        while j < self.n:
            if self.s[j] == open_:
                depth += 1
            elif self.s[j] == close:
                depth -= 1
                if depth == 0:
                    text, self.i = self.s[start:j + 1], j + 1
                    return text
            j += 1
        raise Unparseable(f"an unclosed {open_}")


# ---------------------------------------------------------------- PowerShell

class _Ps:
    """PowerShell: whitespace tokens, its quote forms and here-strings, `( )`, `$( )`, `@( )` and the separators.
    Set-Location is process-wide in PowerShell, so its scopes are not isolated for cwd."""

    def __init__(self, text: str) -> None:
        self.s, self.i, self.n = text, 0, len(text)

    def peek(self, k: int = 0) -> str:
        j = self.i + k
        return self.s[j] if j < self.n else ""

    def parse(self, closer: bool = False) -> list:
        items: list = []
        cmd = Cmd([])
        subs: list = []
        word: list[str] | None = None
        quoted = False

        def end_word() -> None:
            nonlocal word, quoted
            if word is not None:
                cmd.words.append(_w("".join(word), quoted))
                word, quoted = None, False

        def end_cmd() -> None:
            nonlocal cmd, subs
            end_word()
            if cmd.words or cmd.redirects:
                items.append(cmd)
            items.extend(subs)
            cmd, subs = Cmd([]), []

        while self.i < self.n:
            c = self.s[self.i]
            if c in " \t\r":
                end_word()
                self.i += 1
            elif c in "\n;":
                end_cmd()
                self.i += 1
            elif c == "|":
                end_cmd()
                self.i += 2 if self.peek(1) == "|" else 1
            elif c == "&":
                if self.peek(1) == "&":
                    end_cmd()
                    self.i += 2
                elif word is None and not cmd.words:  # the call operator
                    self.i += 1
                else:
                    end_cmd()
                    self.i += 1
            elif c == "<" and self.peek(1) == "#":
                j = self.s.find("#>", self.i + 2)
                if j < 0:
                    raise Unparseable("an unterminated block comment")
                end_word()
                self.i = j + 2
            elif c == "#" and word is None:
                while self.i < self.n and self.s[self.i] != "\n":
                    self.i += 1
            elif c == "@" and word is None and self.peek(1) in ("'", '"') and self.peek(1):
                word, quoted = [self.here_string()], True
            elif c in "$@" and self.peek(1) == "(":  # $( ) and @( ): sub-expressions, run as commands
                word = word if word is not None else []
                word.append(c + "(...)")
                self.i += 2
                subs.append(Scope(self.parse(closer=True), isolated=False))
            elif c == "(":
                end_cmd()
                self.i += 1
                items.append(Scope(self.parse(closer=True), isolated=False))
            elif c == ")":
                end_cmd()
                self.i += 1
                if closer:
                    return items
            elif c in "{}" and word is None:
                end_cmd()
                self.i += 1
            elif c == ">" or (c.isdigit() and word is None and self.peek(1) == ">"):
                end_word()
                self.i += 1 if c == ">" else 2
                if self.peek() == ">":
                    self.i += 1
                if self.peek() == "&":
                    self.i += 1
                    while self.peek().isdigit():
                        self.i += 1
                else:
                    while self.peek() in (" ", "\t") and self.peek():
                        self.i += 1
                    target = self.target_word()
                    if target:
                        cmd.redirects.append(target)
            elif c == "'":
                word = word if word is not None else []
                quoted = True
                self.i += 1
                while True:
                    if self.i >= self.n:
                        raise Unparseable("an unterminated single quote")
                    if self.s[self.i] == "'":
                        if self.peek(1) == "'":
                            word.append("'")
                            self.i += 2
                            continue
                        self.i += 1
                        break
                    word.append(self.s[self.i])
                    self.i += 1
            elif c == '"':
                word = word if word is not None else []
                quoted = True
                self.i += 1
                while True:
                    if self.i >= self.n:
                        raise Unparseable("an unterminated double quote")
                    ch = self.s[self.i]
                    if ch == "`" and self.i + 1 < self.n:
                        word.append(self.s[self.i + 1])
                        self.i += 2
                    elif ch == "$" and self.peek(1) == "(":
                        word.append("$(...)")
                        self.i += 2
                        subs.append(Scope(self.parse(closer=True), isolated=False))
                    elif ch == '"':
                        if self.peek(1) == '"':
                            word.append('"')
                            self.i += 2
                            continue
                        self.i += 1
                        break
                    else:
                        word.append(ch)
                        self.i += 1
            elif c == "`":
                if self.peek(1) == "\n":
                    self.i += 2
                else:
                    word = word if word is not None else []
                    word.append(self.peek(1))
                    self.i += 2
            else:
                word = word if word is not None else []
                word.append(c)
                self.i += 1
        if closer:
            raise Unparseable("an unclosed ( or $(")
        end_cmd()
        return items

    def here_string(self) -> str:
        """@'...'@ or @"..."@: everything up to a line that starts with the closing '@ or "@ is one word."""
        q = self.s[self.i + 1]
        j = self.i + 2
        while j < self.n and self.s[j] in " \t\r":
            j += 1
        if j < self.n and self.s[j] != "\n":
            raise Unparseable("text after a here-string opener")
        end = re.compile(r"^" + re.escape(q) + "@", re.MULTILINE)
        found = end.search(self.s, j + 1)
        if found is None:
            raise Unparseable("an unterminated here-string")
        body = self.s[j + 1:found.start()]
        self.i = found.end()
        return body[:-1] if body.endswith("\n") else body

    def target_word(self) -> W | None:
        out, quote = [], None
        start = self.i
        while self.i < self.n:
            c = self.s[self.i]
            if quote:
                if c == quote:
                    quote = None
                else:
                    out.append(c)
            elif c in "'\"":
                quote = c
            elif c in " \t\r\n;|)":
                break
            else:
                out.append(c)
            self.i += 1
        if quote:
            raise Unparseable("an unterminated quote")
        return _w("".join(out), "'" in self.s[start:self.i] or '"' in self.s[start:self.i]) if out else None


class _Cmd:
    """cmd.exe's /c string: `"` is the only quote, `^` escapes the next character outside quotes, `'` and `#` are
    literal, and `&`, `&&`, `||` and `|` separate commands. `>`/`<` redirections keep their target aside. A leading
    `@` (echo off) is dropped. Parentheses are word characters."""

    def __init__(self, text: str) -> None:
        self.s = text

    def parse(self) -> list:
        items: list = []
        cmd = Cmd([])
        word: list[str] | None = None
        quoted = False
        to_redirect = False
        s, i, n = self.s, 0, len(self.s)

        def end_word() -> None:
            nonlocal word, quoted, to_redirect
            if word is not None:
                w = _w("".join(word), quoted)
                (cmd.redirects if to_redirect else cmd.words).append(w)
                to_redirect = False
            word, quoted = None, False

        def end_cmd() -> None:
            nonlocal cmd
            end_word()
            if cmd.words and cmd.words[0].startswith("@"):
                cmd.words[0] = _w(cmd.words[0][1:], cmd.words[0].quoted)
                if not cmd.words[0]:
                    cmd.words.pop(0)
            if cmd.words or cmd.redirects:
                items.append(cmd)
            cmd = Cmd([])

        while i < n:
            c = s[i]
            if c in " \t\r\n":
                end_word()
                i += 1
            elif c == "^":
                word = word if word is not None else []
                if i + 1 < n:
                    word.append(s[i + 1])
                i += 2
            elif c == '"':
                word = word if word is not None else []
                quoted = True
                j = s.find('"', i + 1)
                if j < 0:
                    raise Unparseable("an unterminated double quote")
                word.append(s[i + 1:j])
                i = j + 1
            elif c in "&|":
                end_cmd()
                i += 2 if s[i + 1:i + 2] == c else 1
            elif c in "<>":
                if word is not None and "".join(word).isdigit() and not quoted:
                    word, quoted = None, False
                end_word()
                i += 1
                if s[i:i + 1] == ">":
                    i += 1
                if s[i:i + 1] == "&":  # 2>&1
                    i += 1
                    while i < n and s[i].isdigit():
                        i += 1
                else:
                    to_redirect = True
            else:
                word = word if word is not None else []
                word.append(c)
                i += 1
        end_cmd()
        return items


def parse_cmd(text: str) -> list[list[str]] | None:
    """The simple commands of a cmd /c string, each as its words; None when it cannot be parsed."""
    items = _items(text, "cmd")
    return None if items is None else _flatten(items)


def _items(text: str, dialect: str) -> list | None:
    if dialect == "raw":
        return None
    try:
        parser = _Ps(text) if dialect == "powershell" else _Cmd(text) if dialect == "cmd" else _Sh(text)
        return parser.parse()
    except (Unparseable, RecursionError, IndexError):
        return None


def _flatten(items: list) -> list[list[str]]:
    out: list[list[str]] = []
    for it in items:
        if isinstance(it, Scope):
            out.extend(_flatten(it.items))
        else:
            out.append([str(w) for w in it.words])
    return [c for c in out if c]


def parse_command(text: str, *, powershell: bool) -> list[list[str]] | None:
    """The simple commands in `text`, each as its words; None when the text cannot be parsed."""
    items = _items(text, "powershell" if powershell else "sh")
    return None if items is None else _flatten(items)


# ---------------------------------------------------------------- argv normalising

_KEYWORDS = {"!", "{", "}", "(", ")", "then", "do", "else", "elif", "if", "while", "until", "time", "fi", "done"}
_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_PS_ASSIGN = re.compile(r"^\$[\w:.]+$")
_PS_ASSIGN_GLUED = re.compile(r"^\$[\w:.]+=(.+)$")
_PS_CAST = re.compile(r"^\[[\w.]+\]$")
_WRAPPERS = {"env", "sudo", "doas", "nohup", "command", "builtin", "exec", "nice", "ionice", "stdbuf", "timeout",
             "xargs"}
_WRAPPER_ARGS = {"env": {"-u", "--unset", "-C", "--chdir", "-S"}, "sudo": {"-u", "-g", "-C", "-D", "-h", "-p", "-r",
                 "-t", "-U", "-T"}, "nice": {"-n"}, "ionice": {"-c", "-n", "-t", "-p"}, "timeout": {"-s", "-k", "--signal", "--kill-after"},
                 "xargs": {"-n", "-I", "-L", "-P", "-d", "-E", "-s", "-a", "--max-args", "--max-procs",
                           "--delimiter", "--arg-file"}}
_GIT_OPT_ARG = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--super-prefix"}


def norm0(word: str) -> str:
    """A program name as rules compare it: basename, lower case, without .exe."""
    base = re.split(r"[\\/]", word)[-1].lower()
    return base[:-4] if base.endswith(".exe") else base


_STILE_RUN_ARGS = {"--placement", "--class", "--name", "--memory-max", "--key", "--reuse-pass", "--cwd", "--timeout"}


def _stile_run(words: Sequence[str], p: Placement | None) -> tuple[int, str | None]:
    """(how many of `words` are `stile run` and its options, its --cwd). (0, None) when `words` is not a `stile run`
    of a command on this placement: one sent to the other placement is that placement's to judge."""
    if len(words) < 3 or norm0(words[0]) != "stile" or words[1] != "run":
        return 0, None
    i, cwd = 2, None
    while i < len(words) and words[i].startswith("-"):
        if words[i] == "--":
            i += 1
            break
        opt, eq, value = words[i].partition("=")
        if opt in _STILE_RUN_ARGS and not eq:
            i += 1
            value = words[i] if i < len(words) else ""
        if opt == "--placement" and value != p:
            return 0, None
        if opt == "--cwd":
            cwd = value
        i += 1
    return (i, cwd) if i < len(words) else (0, None)


def _wrapper_cwds(words: Sequence[str], p: Placement) -> list[str]:
    """The folders the wrappers before the command move into, outermost first: `env -C DIR`, `stile run --cwd DIR`."""
    moves, i = [], 0
    while i < len(words):
        name = norm0(words[i])
        if name == "stile" and (run := _stile_run([*words[i:], "cmd"], p))[0]:
            moves += [run[1]] if run[1] else []
            i += run[0]
            continue
        i += 1
        if name != "env":
            continue
        while i < len(words) and (words[i].startswith("-") or _ASSIGN.match(words[i])):
            opt, eq, value = words[i].partition("=")
            takes = opt in _WRAPPER_ARGS["env"] and not eq
            if takes:
                value = words[i + 1] if i + 1 < len(words) else ""
            if opt in ("-C", "--chdir") and value:
                moves.append(value)
            i += 2 if takes else 1
    return moves


def strip_wrappers(words: Sequence[str], p: Placement | None = None) -> list[str]:
    """The words of the command that actually runs: keywords, assignments (sh `X=1`, PowerShell `$x =`, `[void]`)
    and wrappers (env, sudo, xargs, `stile run` on placement `p`, ...) removed."""
    w, i = list(words), 0
    while i < len(w):
        t = w[i]
        if t in _KEYWORDS or _ASSIGN.match(t) or _PS_CAST.match(t):
            i += 1
            continue
        if _PS_ASSIGN.match(t) and i + 1 < len(w) and w[i + 1] in ("=", "+="):
            i += 2
            continue
        glued = _PS_ASSIGN_GLUED.match(t)
        if glued:
            w[i] = _w(glued.group(1), getattr(t, "quoted", False))
            continue
        name = norm0(t)
        if skip := _stile_run(w[i:], p)[0]:
            i += skip
            continue
        if name not in _WRAPPERS:
            break
        i += 1
        takes = _WRAPPER_ARGS.get(name, set())
        while i < len(w) and (w[i].startswith("-") or (name == "env" and _ASSIGN.match(w[i]))):
            if name == "command" and not w[i].startswith("--") and ("v" in w[i] or "V" in w[i]):
                return []  # `command -v x` only says where x is
            i += 2 if w[i] in takes else 1
        if name == "timeout" and i < len(w):
            i += 1  # the duration
    return w[i:]


_SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
_PS_VALUE_OPTS = {"-executionpolicy", "-ep", "-ex", "-windowstyle", "-w", "-version", "-inputformat", "-if",
                  "-outputformat", "-of", "-o", "-configurationname", "-config", "-workingdirectory", "-wd",
                  "-settingsfile", "-psconsolefile", "-custompipename"}
_PS_COMMAND = {"-command", "-c", "-com", "-comm", "-comma", "-comman", "/command", "/c"}


def _encoded_flag(a: str) -> bool:
    """-EncodedCommand as PowerShell accepts it: -e, -ec, or any prefix of -encodedcommand of 3 letters or more."""
    return a in ("-e", "-ec") or (len(a) >= 3 and "-encodedcommand".startswith(a))


def _decode(payload: str) -> tuple[str, str]:
    """(decoded text, "powershell"), or (payload, "raw") when it does not decode: unparseable inner text."""
    try:
        return base64.b64decode(payload, validate=True).decode("utf-16-le"), "powershell"
    except (ValueError, UnicodeDecodeError):
        return payload, "raw"


def _literal(args: Sequence[str]) -> bool:
    """Arguments that are string literals: no variable, substitution or backtick to follow."""
    return bool(args) and not any(_EXPANSION.search(a) or "`" in a or "$(...)" in a for a in args)


def shell_script(argv: Sequence[str]) -> tuple[str, str] | None:
    """(script, dialect) when argv runs a command string: bash|sh|zsh -c|-lc, eval, pwsh|powershell -Command|-c or
    -EncodedCommand (decoded), Invoke-Expression|iex, cmd /c|/k. None otherwise (a script file, a variable, no
    command). A payload that does not decode comes back in the "raw" dialect, which never parses."""
    name = norm0(argv[0])
    if name == "eval":
        return (" ".join(argv[1:]), "sh") if _literal(argv[1:]) else None
    if name in ("invoke-expression", "iex"):
        args = list(argv[1:])
        if args and args[0].lower() in ("-command", "-c", "-com", "-comm", "-comma", "-comman"):
            args = args[1:]
        return (" ".join(args), "powershell") if _literal(args) else None
    if name in _SHELLS:
        i = 1
        while i < len(argv) and argv[i].startswith(("-", "+")) and argv[i] != "--":
            a = argv[i]
            if a.startswith("-") and not a.startswith("--") and "c" in a[1:]:
                return (argv[i + 1], "sh") if i + 1 < len(argv) else None
            i += 2 if a in ("-o", "+o", "--rcfile", "--init-file") else 1
        return None
    if name in ("pwsh", "powershell"):
        i = 1
        while i < len(argv):
            a = argv[i].lower()
            if a in _PS_COMMAND:
                return (" ".join(argv[i + 1:]), "powershell") if i + 1 < len(argv) else None
            if _encoded_flag(a):
                return _decode(argv[i + 1]) if i + 1 < len(argv) else None
            if a in ("-file", "-f"):
                return None
            if a.startswith("-"):
                i += 2 if a in _PS_VALUE_OPTS else 1
                continue
            # Windows PowerShell takes a positional command; pwsh takes a positional file
            return (" ".join(argv[i:]), "powershell") if name == "powershell" else None
        return None
    if name == "cmd":
        for i, a in enumerate(argv[1:], 1):
            low = a.lower()
            if low in ("/c", "/k"):
                return (" ".join(_cmd_quote(x) for x in argv[i + 1:]), "cmd") if i + 1 < len(argv) else None
            if low.startswith(("/c", "/k")):  # glued: cmd /cwsl --shutdown
                return (" ".join([a[2:], *(_cmd_quote(x) for x in argv[i + 1:])]), "cmd")
    return None


def _cmd_quote(word: str) -> str:
    """A word handed to cmd: a quoted word that holds a cmd separator goes back into double quotes."""
    return f'"{word}"' if getattr(word, "quoted", False) and " " not in word and any(c in word for c in "&|<>") \
        else word


def _git_split(argv: Sequence[str]) -> tuple[tuple[str, ...], list[str]]:
    rest, dirs, i = list(argv[1:]), [], 0
    while i < len(rest):
        t = rest[i]
        if t in _GIT_OPT_ARG:
            if t == "-C" and i + 1 < len(rest):
                dirs.append(rest[i + 1])
            i += 2
        elif t.startswith("-"):
            i += 1
        else:
            break
    return ("git", *rest[i:]), dirs


def git_argv(argv: Sequence[str]) -> tuple[str, ...]:
    """`git <subcommand> ...` with git's global options (-C, -c, --git-dir=, --no-pager, -P, ...) skipped."""
    return _git_split(argv)[0]


_WSL_VALUE_OPTS = {"-d", "--distribution", "-u", "--user", "--cd", "--shell-type", "--distribution-id"}


def _option_region(argv: Sequence[str], start: int) -> list[str]:
    """The words after `start` that can be the program's own options: up to `--`; for wsl, up to the command it runs
    (`-e`, `--exec` or the first positional word)."""
    wsl = norm0(argv[0]) == "wsl"
    out, i = [], start
    while i < len(argv):
        a = argv[i]
        if a == "--":
            break
        if wsl:
            if a in ("-e", "--exec") or not a.startswith("-"):
                break
            if a in _WSL_VALUE_OPTS:
                i += 2
                continue
        out.append(a)
        i += 1
    return out


_SHORT_CLUSTER = re.compile(r"^-[A-Za-z0-9]{2,}$")


def has_flag(words: Sequence[str], flag: str) -> bool:
    """`flag` among `words`: `--long` exactly or as `--long=v`; a one-letter `-x` alone or in a short cluster (-9x)."""
    if flag.startswith("--"):
        return any(w == flag or w.startswith(flag + "=") for w in words)
    if len(flag) == 2 and flag[0] == "-":
        return any(w == flag or (_SHORT_CLUSTER.match(w) and flag[1] in w[1:]) for w in words)
    return flag in words


def _prefix(argv: Sequence[str], prefix: Sequence[str]) -> bool:
    """A rule's argv prefix: the program name (basename, .exe and case ignored), then its literal words in order;
    words of the prefix that are options (`-f`, `--shutdown`) may stand anywhere among the program's options."""
    if not argv or norm0(argv[0]) != norm0(prefix[0]):
        return False
    lits = [t for t in prefix[1:] if not t.startswith("-")]
    flags = [t for t in prefix[1:] if t.startswith("-")]
    if list(argv[1:1 + len(lits)]) != lits:
        return False
    region = _option_region(argv, 1 + len(lits))
    return all(has_flag(region, f) for f in flags)


# ---------------------------------------------------------------- paths

_UNC_WSL = re.compile(r"^[\\/]{2}wsl(\.localhost|\$)([\\/]|$)", re.IGNORECASE)
_MNT = re.compile(r"^/mnt/[A-Za-z](/|$)")
_DRIVE = re.compile(r"^[A-Za-z]:([\\/]|$)")
_MSYS_DRIVE = re.compile(r"^/([A-Za-z])(/|$)")
_EXPANSION = re.compile(r"\$[A-Za-z_{(0-9@*#?!-]")  # a variable or substitution; the $ of \\wsl$\ stays literal


def on_other_fs(path: str | None, p: Placement) -> bool:
    """True only when `path` (absolute, in p's spelling) is positively on the other placement's filesystem."""
    if not path:
        return False
    if p == "windows":
        return bool(_UNC_WSL.match(path))
    return bool(_MNT.match(path) or _DRIVE.match(path))


def resolve(base: str | None, path: str, p: Placement, env: Mapping[str, str]) -> str | None:
    """`path` made absolute against `base` in p's spelling; None when it cannot be known (variables, MSYS roots)."""
    if _EXPANSION.search(path) or "`" in path:
        return None
    if path == "~" or path.startswith(("~/", "~\\")):
        home = env.get("HOME") if p == "wsl" else (env.get("USERPROFILE") or env.get("HOME"))
        if not home:
            return None
        path = home + path[1:]
    if p == "windows":
        msys = _MSYS_DRIVE.match(path)
        if msys and not path.startswith("//"):
            path = f"{msys.group(1).upper()}:\\" + path[3:]
        if _DRIVE.match(path) or path.startswith(("\\\\", "//")):
            return ntpath.normpath(path)
        if path.startswith(("/", "\\")):
            return None  # an MSYS root path such as /tmp: no Windows spelling known
        return ntpath.normpath(ntpath.join(base, path)) if base else None
    if path.startswith("/"):
        return posixpath.normpath(path)
    if _DRIVE.match(path):
        return path
    return posixpath.normpath(posixpath.join(base, path)) if base else None


# ---------------------------------------------------------------- git facts

class GitFacts:
    """The git-state predicates, read lazily through real_git and cached per repo. With no machine, on any git
    failure, or once `budget_s` of git time is spent (the hook has 10 s in all), every git predicate answers False:
    the guard fails open."""

    def __init__(self, m: Machine | None, p: Placement, *, timeout_s: float = 5.0, budget_s: float = 3.0) -> None:
        self.m, self.p, self.timeout_s, self.budget_s = m, p, timeout_s, budget_s
        self._cache: dict[tuple[str, str], bool] = {}
        self._roots: set[str] | None = None
        self._deadline: float | None = None

    def _git(self, repo: str, *args: str):
        if self.m is None:
            return None
        now = time.monotonic()
        if self._deadline is None:
            self._deadline = now + self.budget_s
        remaining = self._deadline - now
        if remaining <= 0.05:
            return None
        try:
            r = gitx.run_git(self.m, self.p, repo, *args, timeout_s=min(self.timeout_s, remaining), check=False)
        except Exception:  # noqa: BLE001 - a fact we cannot read is False
            return None
        return r if r.code == 0 and not r.timed_out else None

    def _cached(self, what: str, repo: str | None, fn: Callable[[str], bool]) -> bool:
        if not repo:
            return False
        key = (what, repo)
        if key not in self._cache:
            try:
                self._cache[key] = bool(fn(repo))
            except Exception:  # noqa: BLE001
                self._cache[key] = False
        return self._cache[key]

    def _main(self, repo: str) -> str:
        try:
            r = self.m.repo_at(repo, self.p) if self.m else None
        except Exception:  # noqa: BLE001
            r = None
        return r.main if r else "main"

    def _is_checkout_of(self, rf, repo: str) -> bool:
        """True only when `repo` is the managed clone or one of its worktrees: its git common dir is the clone's own
        `.git`. A throwaway repo that merely sits under the clone or the worktrees root (a test fixture's temp dir) has
        a git dir of its own, so it is nobody's guarded main. Any doubt answers False (fail open)."""
        r = self._git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
        if r is None or not r.out.strip():
            return False
        mod = ntpath if self.p == "windows" else posixpath
        native = (self.p == "windows") == (os.name == "nt")  # realpath only reads this machine's filesystem

        def norm(x: str) -> str:
            return mod.normcase(mod.normpath(os.path.realpath(x) if native else x))

        return norm(r.out.strip()) == norm(mod.join(rf.clone(self.m, self.p), ".git"))

    def head_is_main(self, repo: str | None) -> bool:
        def read(repo: str) -> bool:
            # Only the machine's repos have a guarded main; a scratch or test repo's main is nobody's local main.
            rf = self.m.repo_at(os.path.abspath(repo), self.p) if self.m is not None else None
            if rf is None or rf.merge == "direct":  # a direct repo's main is committed on and pushed to origin
                return False
            if not self._is_checkout_of(rf, repo):
                return False
            r = self._git(repo, "symbolic-ref", "-q", "HEAD")
            return r is not None and r.out.strip() == f"refs/heads/{self._main(repo)}"
        return self._cached("main", repo, read)

    def branch_is_other(self, repo: str | None) -> bool:
        def read(repo: str) -> bool:
            r = self._git(repo, "symbolic-ref", "-q", "--short", "HEAD")
            if r is None or not r.out.strip():
                return False
            b = r.out.strip()
            remote = self._git(repo, "config", "--get", f"branch.{b}.remote")
            if remote is not None and remote.out.strip() in ("windows", "wsl"):
                return True
            o = other(self.p)
            if self._git(repo, "rev-parse", "--verify", "-q", f"refs/remotes/{o}/{b}") is None:
                return False
            common = self._git(repo, "rev-parse", "--git-common-dir")
            if common is None:
                return False
            cdir = common.out.strip()
            if not os.path.isabs(cdir):
                cdir = os.path.join(repo, cdir)
            with open(os.path.join(cdir, "logs", "refs", "heads", *b.split("/")), encoding="utf-8",
                      errors="replace") as f:
                first = f.readline()  # reflog line 1: the branch's creation
            return f"branch: Created from {o}/" in first
        return self._cached("other", repo, read)

    def repo_on_other_fs(self, repo: str | None) -> bool:
        return on_other_fs(repo, self.p)

    def _mod(self):
        return ntpath if self.p == "windows" else posixpath

    def _norm(self, path: str) -> str:
        mod = self._mod()
        return mod.normcase(mod.normpath(path))

    def protected_roots(self) -> set[str]:
        """The folders no agent may delete by hand: the repos root, and for each repo of this placement its clone and its
        worktrees folder (normalised). Empty without a machine."""
        if self._roots is None:
            roots: set[str] = set()
            if self.m is not None:
                roots.add(self._norm(self.m.placements[self.p].repos_root))
                for r in self.m.repos:
                    if self.p in r.placements:
                        roots.add(self._norm(r.clone(self.m, self.p)))
                        if self.p in r.worktrees:
                            roots.add(self._norm(r.worktrees[self.p]))
            self._roots = roots
        return self._roots

    def _registered_worktree(self, path: str) -> bool:
        """`path` holds a `.git` file whose gitdir is `<managed clone>/.git/worktrees/<id>`: a worktree of a machine-file
        repo wherever it sits. Read from this machine's filesystem only; any doubt answers False."""
        if self.m is None or (self.p == "windows") != (os.name == "nt"):
            return False
        try:
            with open(os.path.join(path, ".git"), encoding="utf-8", errors="replace") as f:
                head = f.readline().strip()
        except OSError:
            return False
        if not head.startswith("gitdir:"):
            return False
        gitdir = head[len("gitdir:"):].strip()
        if not gitdir:
            return False
        if not os.path.isabs(gitdir):
            gitdir = os.path.join(path, gitdir)
        g = self._norm(gitdir)
        mod = self._mod()
        for r in self.m.repos:
            if self.p in r.placements:
                base = self._norm(mod.join(r.clone(self.m, self.p), ".git", "worktrees"))
                if g.startswith(base + mod.sep):
                    return True
        return False

    def is_worktree_root(self, path: str | None, leftover_ok: bool = True) -> bool:
        """True when `path` (absolute, in this placement's spelling) is exactly a protected root or a registered worktree."""
        if not path:
            return False
        try:
            n = self._norm(path)
            if leftover_ok and ".stile-removing-" in self._mod().basename(n):  # what a part-way `stile worktree remove` leaves to clear
                return False
            return n in self.protected_roots() or self._registered_worktree(path)
        except Exception:  # noqa: BLE001 - a fact we cannot read is False
            return False

    def _glob(self, pattern: str) -> list[str]:
        """The folders on this machine's disk that `pattern` names (none for the other placement's spelling)."""
        if self.m is None or (self.p == "windows") != (os.name == "nt"):
            return []
        found = list(itertools.islice(glob.iglob(pattern), _GLOB_CAP + 1))  # stop at the cap, never walk past it
        return found if len(found) <= _GLOB_CAP else []  # over the cap: unresolvable, so allowed

    def glob_hits_worktree_root(self, pattern: str | None) -> bool:
        """True when the glob `pattern` (absolute) names a protected root or a registered worktree. Each segment is matched
        on its own (`*` never crosses a slash); matches on this machine's disk are checked too."""
        if not pattern:
            return False
        try:
            mod = self._mod()
            segs = self._norm(pattern).split(mod.sep)
            for root in self.protected_roots():
                parts = root.split(mod.sep)
                if len(parts) == len(segs) and all(fnmatch.fnmatchcase(a, b) for a, b in zip(parts, segs)):
                    return True
            return any(self.is_worktree_root(x) for x in self._glob(pattern))
        except Exception:  # noqa: BLE001
            return False
        return False

    def dest_on_other_fs(self, paths: Sequence[str | None]) -> bool:
        return any(on_other_fs(x, self.p) for x in paths)


# ---------------------------------------------------------------- simple commands

@dataclass(frozen=True, slots=True)
class Simple:
    words: tuple[str, ...]  # as parsed (W, with .quoted, for parsed text)
    argv: tuple[str, ...]  # the command that runs (wrappers stripped)
    cwd: str | None  # the working directory it runs in, None when unknown
    redirects: tuple[str, ...] = ()  # redirection targets
    piped: tuple[str, ...] = ()  # for xargs: the words of an echo or printf run just before it, which it likely reads


_CD = {"cd", "chdir", "set-location", "sl"}
_PUSHD = {"pushd", "push-location", "pushl"}
_POPD = {"popd", "pop-location", "popl"}
MAX_UNWRAP = 3


@dataclass
class _Where:
    cwd: str | None
    stack: list


class Simples(list):
    """The simple commands of a call, plus every inner script text (`scripts`, for the regex rules) and the inner
    texts that were not parsed, past the depth limit or unparseable (`raw`, for the raw-substring fallback)."""

    def __init__(self) -> None:
        super().__init__()
        self.scripts: list[str] = []
        self.raw: list[str] = []


def simple_commands(call: Call) -> list[Simple] | None:
    """The call's simple commands, each with the cwd it runs in; None when the command text does not parse.

    cd follows through compound commands; a subshell, `$( )` or backtick scope keeps its cd to itself; pushd/popd
    (Push-Location/Pop-Location) push and pop. Shell wrappers' command strings are parsed and walked too, up to
    MAX_UNWRAP deep."""
    if call.argv is not None:
        items: list | None = [Cmd([W(a) for a in call.argv])]
    else:
        items = _items(call.command or "", "powershell" if call.powershell else "sh")
    if items is None:
        return None
    start = resolve(None, call.cwd, call.placement, call.env) if call.cwd else None
    out = Simples()
    _walk(items, _Where(start, []), out, call, 0)
    return out


def _walk(items: list, where: _Where, out: Simples, call: Call, depth: int) -> None:
    p, env = call.placement, call.env
    for it in items:
        if isinstance(it, Scope):
            _walk(it.items, _Where(where.cwd, list(where.stack)) if it.isolated else where, out, call, depth)
            continue
        argv = strip_wrappers(it.words, p)
        cwd = where.cwd
        for moved in _wrapper_cwds(it.words[:len(it.words) - len(argv)], p) if argv else ():
            cwd = resolve(cwd, moved, p, env)
        if not argv:
            if it.redirects:
                out.append(Simple(tuple(it.words), (), cwd, tuple(it.redirects)))
            continue
        piped: tuple[str, ...] = ()
        prev = out[-1] if out else None
        if norm0(it.words[0]) == "xargs" and prev is not None and prev.argv and norm0(prev.argv[0]) in ("echo", "printf"):
            piped = tuple(w for w in prev.argv[1:] if not w.startswith("-"))[1 if norm0(prev.argv[0]) == "printf" else 0:]
        out.append(Simple(tuple(it.words), tuple(argv), cwd, tuple(it.redirects), piped))
        name = norm0(argv[0])
        if name in _CD or name in _PUSHD:
            args = [a for a in argv[1:] if not a.startswith("-")]
            if name in _PUSHD:
                where.stack.append(where.cwd)
            if args:
                where.cwd = resolve(where.cwd, args[0], p, env)
            elif len(argv) == 1 and name in _CD:
                where.cwd = resolve(None, "~", p, env)
            else:
                where.cwd = None  # cd -, or an option form we do not follow
        elif name in _POPD:
            where.cwd = where.stack.pop() if where.stack else None
        script = shell_script(argv)
        if script is not None:
            out.scripts.append(script[0])
            inner = _items(*script) if depth < MAX_UNWRAP else None
            if inner is None:
                out.raw.append(script[0])  # past the limit or unparseable: raw text for regex and reads (M-7)
            else:
                _walk(inner, _Where(cwd, list(where.stack)), out, call, depth + 1)


# ---------------------------------------------------------------- matching

def _dest_args(gargv: Sequence[str]) -> list[str]:
    """The path arguments after `git worktree <sub>`: the first positional for add (its destination), every
    positional for move, remove, repair, lock and unlock."""
    sub, args = gargv[2], list(gargv[3:])
    takes = {"-b", "-B", "--reason"}
    out, i, positional = [], 0, False
    while i < len(args):
        t = args[i]
        if positional or not t.startswith("-") or t == "-":
            out.append(t)
        elif t == "--":
            positional = True
        elif t in takes:
            i += 1
        i += 1
    return out[:1] if sub == "add" else out


def _command_level(m: Match) -> bool:
    return bool(m.argv or m.argv_any or m.flags_any or m.flags_none or m.repo_on_other_fs or m.dest_on_other_fs
                or m.git_head_is_main or m.branch_is_other or m.target_is_worktree)


_GLOB_CAP = 200
_GLOB = re.compile(r"[*?\[]")
_PS_PATH_OPTS = {"-path", "-literalpath", "-lp"}
_PS_VALUE_OPTS_RM = {"-include", "-exclude", "-filter", "-credential", "-stream", "-ea", "-erroraction", "-ev",
                     "-errorvariable", "-wa", "-warningaction", "-wv", "-warningvariable", "-iv",
                     "-informationvariable", "-ia", "-informationaction", "-ov", "-outvariable", "-ob",
                     "-outbuffer", "-pv", "-pipelinevariable"}
_PS_NAMES = {"remove-item", "ri", "del", "erase", "rd"}  # the names whose arguments are PowerShell's: comma lists, -Path
_CMD_SWITCH = re.compile(r"^/[A-Za-z]$")


_MOVERS = {"mv", "move", "move-item", "mi"}
_REMOVERS = {"rm", "rmdir", "unlink", "remove-item", "ri", "rd", "del", "erase"}


def _paths(argv: Sequence[str], p: Placement) -> tuple[list[str], int, bool]:
    """The path arguments of an rm-like or mv-like command: positionals (all of them after `--`), PowerShell's -Path and
    -LiteralPath values (comma lists split), never option words or the values of the options that take one. Also the
    count of positionals and whether -Path or -t named paths."""
    out: list[str] = []
    ps = norm0(argv[0]) in _PS_NAMES or p == "windows"
    positional, i, npos, named = False, 1, 0, False
    while i < len(argv):
        t = argv[i]
        key, colon, _ = t.lower().partition(":") if ps and t.startswith("-") else (t.lower(), "", "")
        if positional or not (t.startswith("-") or (p == "windows" and _CMD_SWITCH.match(t))):
            out.extend(x for x in (t.split(",") if ps else [t]) if x)
            npos += 1
        elif t == "--":
            positional = True
        elif key in _PS_PATH_OPTS:
            raw = t.split(":", 1)[1] if colon else (argv[i + 1] if i + 1 < len(argv) else "")
            i += 0 if colon else 1
            out.extend(x for x in raw.split(",") if x)
            named = True
        elif t == "-t" or t.startswith("--target-directory"):  # mv -t DEST SRC...: every positional is a source
            named = True
            if t == "-t":
                i += 1
        elif ps and key in _PS_VALUE_OPTS_RM and not colon:
            i += 1
        i += 1
    return out, npos, named


_FIND_SELECTIVE = {"-name", "-iname", "-path", "-ipath", "-wholename", "-iwholename", "-regex", "-iregex", "-newer",
                   "-mtime", "-mmin", "-atime", "-amin", "-ctime", "-cmin", "-size", "-empty", "-perm", "-user", "-group",
                   "-links", "-samefile", "-inum", "-anewer", "-cnewer", "-newerat", "-newerct", "-newermt"}
# -type, -mindepth, -maxdepth, -depth, -xdev, -mount, -follow, -L, -P, -H and -print* do not narrow what is deleted


def _find_targets(argv: Sequence[str]) -> list[str]:
    """The start paths of a `find` that deletes (`-delete`, or `-exec`/`-execdir`/`-ok` of a remover); none otherwise."""
    rest = list(argv[1:])
    i = 0
    while i < len(rest) and rest[i] in ("-H", "-L", "-P", "-O0", "-O1", "-O2", "-O3"):
        i += 1
    start = i
    while i < len(rest) and not (rest[i].startswith("-") or rest[i] in ("(", "!", ",")) :
        i += 1
    paths, expr = rest[start:i] or ["."], rest[i:]  # no start path means `.`
    for j, e in enumerate(expr):
        if e in _FIND_SELECTIVE:
            return []  # a filter before the action narrows it: not a wipe of the whole tree
        if e == "-delete" or (e in ("-exec", "-execdir", "-ok", "-okdir") and j + 1 < len(expr)
                              and norm0(expr[j + 1]) in _REMOVERS):
            return paths
    return []


def _delete_targets(s: Simple, p: Placement) -> tuple[list[str], bool]:
    """(paths a command deletes or moves away, whether it is a mover). find with -delete or -exec rm gives its start paths,
    xargs of a remover also the words of the echo before it, mv every source (all but the last positional)."""
    argv = s.argv
    name = norm0(argv[0])
    if name == "find":
        return _find_targets(argv), False
    paths, npos, named = _paths(argv, p)
    if name in _MOVERS:
        return (paths if named or npos < 2 else paths[:-1]), True
    return paths + list(s.piped), False


def _targets_worktree(s: Simple, call: Call, facts: GitFacts) -> bool:
    """A path this command deletes or moves away is exactly a worktree root, a clone, a worktrees folder or the repos
    root. A path inside one (a build dir) or one that cannot be resolved is not a hit. `$PWD` is the working directory."""
    targets, mover = _delete_targets(s, call.placement)
    for t in targets:
        if s.cwd and "$PWD" in t.upper().replace("${PWD}", "$PWD"):
            t = re.sub(r"\$\{?PWD\}?", lambda _: s.cwd, t, flags=re.IGNORECASE)
        path = resolve(s.cwd, t, call.placement, call.env)
        if path is None:
            continue
        # only stile renames a tree to `.stile-removing-*`, in process: a command line may not use the leftover exemption
        hit = facts.glob_hits_worktree_root(path) if _GLOB.search(t) else facts.is_worktree_root(path, leftover_ok=not mover)
        if hit:
            return True
    return False


def _past_options(argv: Sequence[str], prefix: Sequence[str], value_options: Sequence[str] = ()) -> Sequence[str]:
    """`argv` with the options between the program and the prefix's first literal word moved behind its literal words:
    each word starting with - or +, and the one word straight after such a word when it holds / \\ . or = (a value,
    not a subcommand). An option in `value_options` takes the next word with it, whatever it holds."""
    lits = [t for t in prefix[1:] if not t.startswith("-")]
    if not lits:
        return argv
    i, after_option = 1, False
    while i < len(argv) and argv[i] != lits[0]:
        if argv[i] in value_options:
            after_option = False
            i += 2
            continue
        if argv[i].startswith(("-", "+")):
            after_option = True
        elif after_option and any(c in argv[i] for c in "/\\.="):
            after_option = False
        else:
            return argv
        i += 1
    end = i + len(lits)
    return (argv[0], *argv[i:end], *argv[1:i], *argv[end:])


def _simple_match(m: Match, s: Simple, call: Call, facts: GitFacts, *, value_options: Sequence[str] | None = None) -> bool:
    """`value_options` given: options before a prefix's next word are stepped over (repo rules only)."""
    if not s.argv:
        return False
    prefixes = ([m.argv] if m.argv else []) + list(m.argv_any)
    is_git = norm0(s.argv[0]) == "git"
    argv, dirs = _git_split(s.argv) if is_git else (s.argv, [])
    if prefixes and not any(_prefix(argv if value_options is None else _past_options(argv, pre, value_options), pre)
                            for pre in prefixes):
        return False
    region = _option_region(argv, 1)
    if m.flags_any and not any(has_flag(region, f) for f in m.flags_any):
        return False
    if m.flags_none and any(has_flag(region, f) for f in m.flags_none):
        return False
    repo = s.cwd
    for d in dirs:
        repo = resolve(repo, d, call.placement, call.env)
    if m.repo_on_other_fs or m.dest_on_other_fs:  # alternatives of each other (machine.Match)
        hit = m.repo_on_other_fs and facts.repo_on_other_fs(repo)
        if not hit and m.dest_on_other_fs and is_git and len(argv) > 2 and argv[1] == "worktree":
            hit = facts.dest_on_other_fs([resolve(repo, x, call.placement, call.env) for x in _dest_args(argv)])
        if not hit:
            return False
    if m.git_head_is_main and not facts.head_is_main(repo):
        return False
    if m.branch_is_other and not facts.branch_is_other(repo):
        return False
    if m.target_is_worktree and not _targets_worktree(s, call, facts):
        return False
    return True


_PYTHON = re.compile(r"^(python(\d+(\.\d+)*)?|py|pythonw)$")


def _module_argv(argv: Sequence[str]) -> list[str] | None:
    """`python -m tool ui` as the argv `tool ui`; None when argv is not an interpreter run with -m."""
    if not argv or not _PYTHON.match(norm0(argv[0])):
        return None
    i = 1
    while i < len(argv):
        w = argv[i]
        if w == "-" or not w.startswith("-"):
            return None
        if w.startswith("--"):
            if w == "--check-hash-based-pycs":
                i += 2
                continue
            if w.startswith("--check-hash-based-pycs="):
                i += 1
                continue
            return None
        # The Windows launcher accepts version selectors before Python's options.
        if i == 1 and norm0(argv[0]) == "py" and re.fullmatch(r"(?:-\d+(?:\.\d+)*(?:-(?:32|64))?|-V:[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?)", w):
            i += 1
            continue
        cluster = w[1:]
        j = 0
        while j < len(cluster):
            option = cluster[j]
            if option in "mc":
                if option == "c":
                    return None
                rest = cluster[j + 1:]
                return ([rest, *argv[i + 1:]] if rest else
                        list(argv[i + 1:]) if i + 1 < len(argv) else None)
            if option in "WX":
                # The rest of this token, if present, is the option's value.
                if j + 1 == len(cluster):
                    i += 1
                break
            if option not in "bBdEhiIOPqRsSuvVx":
                return None
            if option in "hV":
                return None
            j += 1
        i += 1
    return None


def _reads_hit(names: Sequence[str], s: Simple) -> bool:
    """A `reads` name with a space is an argv prefix (`tool ui`, also as `python -m tool ui`). Any other name hits a word that contains it and
    is unquoted, or looks like a path (has / or \\, or starts with ~). A quoted message or pattern never hits."""
    for name in names:
        if " " in name:
            pre = name.split()
            if s.argv and _prefix(s.argv, pre):
                return True
            mod = _module_argv(s.argv) if s.argv else None
            if mod and _prefix(mod, pre):
                return True
            continue
        for w in (*s.words, *s.redirects):
            if name in w and (not getattr(w, "quoted", False) or "/" in w or "\\" in w or w.startswith("~")):
                return True
    return False


# The codex forms of rules that are not argv-only (spec 4.6.1: G-ALLOW's codex form is this prefix).
CODEX_FORMS: dict[str, list[tuple[str, ...]]] = {"G-ALLOW": [("env", "STILE_ALLOW=1")]}


def codex_prefixes(rule: Rule) -> list[tuple[str, ...]]:
    """Codex's prefix rules for `rule`: argv prefixes, each expanded by flags_any; [] when codex cannot express it."""
    if rule.id in CODEX_FORMS:
        return list(CODEX_FORMS[rule.id])
    m = rule.match
    if m.cwd_under or m.regex or m.reads or m.flags_none or m.repo_on_other_fs or m.dest_on_other_fs \
            or m.git_head_is_main or m.branch_is_other or m.target_is_worktree:
        return []
    prefixes = ([m.argv] if m.argv else []) + list(m.argv_any)
    if m.flags_any:
        return [(*pre, f) for pre in prefixes for f in m.flags_any]
    return [tuple(pre) for pre in prefixes]


def _text(call: Call) -> str:
    return call.command if call.command is not None else " ".join(call.argv or ())


def hits(rule: Rule, call: Call, simples: list[Simple] | None, facts: GitFacts) -> bool:
    """Whether `rule` matches `call` as `call.enforcer` can evaluate it. Does not look at enforcer lists."""
    m = rule.match
    if call.enforcer == "codex":  # codex's literal prefix rules on the words as given
        pres = codex_prefixes(rule)
        return bool(pres) and simples is not None and any(
            list(s.words[:len(pre)]) == list(pre) for s in simples for pre in pres)
    if call.enforcer == "shim":
        if m.cwd_under or m.regex or m.reads or not _command_level(m) or simples is None:
            return False
        return any(_simple_match(m, s, call, facts) for s in simples)
    # claude: every field
    if simples is None and (_command_level(m) or m.cwd_under):
        return False  # 4.6.2: unparseable text meets the regex and reads rules only
    text = _text(call)
    scripts = getattr(simples, "scripts", [])
    if m.regex and not any(re.search(m.regex, t) for t in (text, *scripts)):
        return False
    if m.reads:
        if simples is None:
            if not any(r in text for r in m.reads):  # unparseable: the raw substring
                return False
        elif not (any(_reads_hit(m.reads, s) for s in simples)
                  or any(r in t for t in getattr(simples, "raw", []) for r in m.reads)):
            return False
    if m.cwd_under:
        cwd = resolve(None, call.cwd, call.placement, call.env) if call.cwd else None
        if m.cwd_under == "{other_fs}":
            if not on_other_fs(cwd, call.placement):
                return False
        elif not cwd or not _under(cwd, m.cwd_under, call.placement):
            return False
    if _command_level(m):
        return any(_simple_match(m, s, call, facts) for s in simples or ())
    return True


def repo_hits(rule: Rule, call: Call, simples: list[Simple], facts: GitFacts) -> bool:
    """Whether a manifest rule matches one of the simple commands that act on its repo. Every field holds on that one
    command; `regex` is matched from the start of its words joined by one space, the program as its bare name, so a
    mention inside an argument is not the command. Options before the prefix's next word are stepped over."""
    m = rule.match
    return any(_simple_match(m, s, call, facts, value_options=rule.value_options)
               and (not m.regex or re.match(m.regex, " ".join([norm0(s.argv[0]), *s.argv[1:]])) is not None)
               for s in simples)


def _alternates(pattern: str) -> bool:
    """Whether the pattern has a `|` outside every group and class."""
    bare = re.sub(r"\\.|\[(?:\\.|[^\]\\])*\]", "", pattern, flags=re.DOTALL)
    while (less := re.sub(r"\([^()]*\)", "", bare)) != bare:
        bare = less
    return "|" in bare


def never_matches(pattern: str) -> str:
    """Why a manifest `regex` cannot meet any command in repo_hits, or "". The text it meets starts with the program's
    bare name in lower case; only the pattern's plain leading text is judged."""
    if _alternates(pattern):
        return ""
    body = re.sub(r"^(\^|\\A|\\b)+", "", pattern)
    if re.match(r"\\?\.\\?/", body):
        return "it starts with ./, and the program is its bare name"
    if body.startswith("-") or body.startswith("\\-"):
        return "it starts with an option, and the text starts with the program's name"
    name = re.match(r"(?:[A-Za-z0-9_]|\\?-)*", body).group()
    if body[len(name):len(name) + 1] in ("?", "*", "{"):
        name = name[:-1]  # the last character is optional or repeated
    if name != name.lower():
        return "the program's name has a capital, and it is matched in lower case"
    return ""


def _under(path: str, base: str, p: Placement) -> bool:
    mod = ntpath if p == "windows" else posixpath
    a, b = mod.normcase(mod.normpath(path)), mod.normcase(mod.normpath(base))
    return a == b or a.startswith(b.rstrip("\\/") + mod.sep)


def matches(rule: Rule, call: Call, facts: GitFacts) -> bool:
    """Whether `rule` applies to `call`: its enforcer and placement are listed and its match holds."""
    if call.enforcer not in rule.enforcers or call.placement not in rule.placements:
        return False
    try:
        return hits(rule, call, simple_commands(call), facts)
    except Exception:  # noqa: BLE001 - fail open
        return False
