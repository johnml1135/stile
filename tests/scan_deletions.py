"""Find code that can delete a worktree, a folder, a file or a branch (shared by tests/test_single_owner.py).

An AST scan, not a proof: it resolves import aliases and simple `x = shutil.rmtree` assignments, reads argv built as
lists, and flags dynamic `getattr` and dynamic `git worktree <sub>` calls. Review still has to back it up (ADR 0009).
"""
from __future__ import annotations

import ast
import re

_REMOVER_QUALS = {"shutil.rmtree": "rmtree", "os.remove": "os.remove", "os.unlink": "os.unlink",
                  "os.rmdir": "os.rmdir", "os.removedirs": "os.removedirs"}
_REMOVER_ATTRS = {"unlink": "unlink", "rmdir": "rmdir", "rmtree": "rmtree", "removedirs": "removedirs"}
_REMOVER_NAMES = set(_REMOVER_ATTRS) | {"remove"}
_SHELL_REMOVERS = {"rm", "rmdir", "rd", "del", "remove-item", "ri"}
_DELETE_FLAG = re.compile(r"^(-[A-Za-z]*[dD][A-Za-z]*|--delete)$")
_TEXT = re.compile(r"\bgit\b(\s+-C\s+\S+)?\s+(worktree\s+(remove|prune)\b|branch\s+(-[A-Za-z]*[dD]|--delete)\b"
                   r"|update-ref\s+(-d|--delete|--stdin)\b)")
_SHELL_TEXT = re.compile(r"Remove-Item|(^|[\s;&|(])(rm|rmdir|rd|del)\s", re.IGNORECASE)


def _aliases(tree: ast.AST) -> dict[str, str]:
    """name -> dotted origin, for imports and plain assignments, anywhere in the file (scope is ignored: it only ever
    errs towards flagging more)."""
    alias: dict[str, str] = {}
    for _ in range(2):
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    alias[(a.asname or a.name).split(".")[0]] = a.name if a.asname else a.name.split(".")[0]
            elif isinstance(node, ast.ImportFrom) and node.module:
                for a in node.names:
                    alias[a.asname or a.name] = f"{node.module}.{a.name}"
            elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                if (q := _qual(node.value, alias)) is not None and q != node.targets[0].id:
                    alias[node.targets[0].id] = q
    return alias


def _qual(node: ast.AST, alias: dict[str, str]) -> str | None:
    if isinstance(node, ast.Name):
        return alias.get(node.id, node.id)
    if isinstance(node, ast.Attribute):
        base = _qual(node.value, alias)
        return None if base is None else f"{base}.{node.attr}"
    return None


def _const(node: ast.AST) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _strings(node: ast.AST):
    for child in ast.walk(node):
        if isinstance(child, ast.Constant) and isinstance(child.value, str):
            yield child.value


def _sequence_kinds(elems: list[str | None]) -> list[str]:
    kinds = []
    for i, e in enumerate(elems):
        if e == "worktree":
            nxt = elems[i + 1] if i + 1 < len(elems) else "-"
            if nxt is None:
                kinds.append("worktree dynamic subcommand")
            elif nxt in ("remove", "prune"):
                kinds.append("worktree remove/prune")
    if "branch" in elems and any(e and _DELETE_FLAG.match(e) for e in elems):
        kinds.append("branch delete")
    if "update-ref" in elems and any(e in ("-d", "--delete", "--stdin") for e in elems):
        kinds.append("update-ref delete")
    if any(e and e.lower() in _SHELL_REMOVERS for e in elems):
        kinds.append("shell removal")
    return kinds


def scan_source(text: str, rel: str) -> list[tuple[str, str, int, str]]:
    """(file, enclosing function, line, kind) for each place `text` can delete something."""
    tree = ast.parse(text, filename=rel)
    alias = _aliases(tree)
    found: set[tuple[str, str, int, str]] = set()

    def add(func: str, node: ast.AST, kind: str) -> None:
        found.add((rel, func, node.lineno, kind))

    def visit(node: ast.AST, func: str) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            func = node.name
        if isinstance(node, ast.Call):
            f = node.func
            q = _qual(f, alias)
            if q in _REMOVER_QUALS:
                add(func, node, _REMOVER_QUALS[q])
            elif isinstance(f, ast.Attribute) and f.attr in _REMOVER_ATTRS:
                add(func, node, _REMOVER_ATTRS[f.attr])
            if q == "getattr" and len(node.args) >= 2:
                name = _const(node.args[1])
                if name is None or name in _REMOVER_NAMES:
                    add(func, node, "dynamic getattr")
            elems = [_const(a) if not isinstance(a, ast.Starred) else None for a in node.args]
            for kind in _sequence_kinds(elems):
                add(func, node, kind)
            for a in node.args:
                for s in _strings(a):
                    if _TEXT.search(s):
                        add(func, node, "git command text")
                    if _SHELL_TEXT.search(s):
                        add(func, node, "shell removal")
        elif isinstance(node, (ast.List, ast.Tuple)):
            for kind in _sequence_kinds([_const(e) if not isinstance(e, ast.Starred) else None for e in node.elts]):
                add(func, node, kind)
        for child in ast.iter_child_nodes(node):
            visit(child, func)
    visit(tree, "<module>")
    return sorted(found)
