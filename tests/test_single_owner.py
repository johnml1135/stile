"""One owner for worktree deletion (epic #1, ADR 0009): no module but stile/worktree_state.py removes a worktree.

The scan reads every stile source file and fails on a call that removes a worktree folder (`shutil.rmtree`, `os.rmdir`,
`os.removedirs`), runs `git worktree remove` or `prune`, `git branch -D` / `-d` / `--delete`, or `git update-ref -d`. A
deletion that is not of a worktree (a staging folder, a lease file, a stile ref) is listed in ALLOWED with the reason it
is safe, so adding another one is a visible, reviewed change. The owner module itself is not scanned.
"""
import ast
import re
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "stile"
OWNER = "stile/worktree_state.py"

_REMOVERS = {"rmtree", "rmdir", "removedirs"}
_GIT_TEXT = re.compile(r"\bgit\b(\s+-C\s+\S+)?\s+(worktree\s+(remove|prune)|branch\s+(-D|-d|--delete)\b)")

# (file, enclosing function) -> why it does not delete a worktree or a branch someone could miss.
ALLOWED = {
    ("stile/adopt.py", "_orphan"): "removes adopt's own staging folder under .git/stile-tmp, never a worktree",
    ("stile/adopt.py", "_retire"): "update-ref -d of the old clone's branch after the same commit is saved at refs/stile-adopted/heads/<branch>; the worktree is moved to another clone, not deleted",
    ("stile/adopt.py", "rollback"): "update-ref -d, guarded by the old value, of the branch this same adopt run created in the target clone; nothing else held it",
    ("stile/install.py", "_install_skill"): "replaces stile's own skill folder and its staging folders",
    ("stile/install.py", "_sweep_skill_temps"): "sweeps stile's own skill staging folders",
    ("stile/doctor_hosts.py", "check_dw3"): "asks the guard whether `git worktree prune` is blocked; it runs nothing",
    ("stile/doctor_hosts.py", "_agent_config"): "asks codex's rules whether `git worktree prune` is forbidden; it runs nothing",
    ("stile/twin.py", "new_twin"): "update-ref -d of a twin's own refs/stile/twin/<sha> ref on rollback, a stile ref and no branch",
    ("stile/twin.py", "_remove_local"): "update-ref -d of a twin's own refs/stile/twin/<sha> ref, a stile ref and no branch; the twin's worktree goes through worktrees.remove_worktree",
}


def _strings(node: ast.AST) -> set[str]:
    out = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Constant) and isinstance(child.value, str):
            out.add(child.value)
    return out


def _hits(path: Path, rel: str | None = None) -> list[tuple[str, str, int, str]]:
    rel = rel or path.relative_to(ROOT).as_posix()
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
    found = []

    def visit(node: ast.AST, func: str) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            func = node.name
        if isinstance(node, ast.Call):
            f = node.func
            name = f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else ""
            if name in _REMOVERS:
                found.append((rel, func, node.lineno, f"calls {name}"))
            direct = {a.value for a in [*node.args, *[e for a in node.args if isinstance(a, (ast.List, ast.Tuple)) for e in a.elts]]
                      if isinstance(a, ast.Constant) and isinstance(a.value, str)}
            if "worktree" in direct and direct & {"remove", "prune"}:
                found.append((rel, func, node.lineno, "runs git worktree remove/prune"))
            if "branch" in direct and direct & {"-D", "-d", "--delete"}:
                found.append((rel, func, node.lineno, "runs git branch -D/-d"))
            if "update-ref" in direct and "-d" in direct:
                found.append((rel, func, node.lineno, "runs git update-ref -d"))
            for s in direct:
                if _GIT_TEXT.search(s):
                    found.append((rel, func, node.lineno, f"runs {s!r}"))
        for child in ast.iter_child_nodes(node):
            visit(child, func)
    visit(tree, "<module>")
    return found


def scan() -> list[tuple[str, str, int, str]]:
    out = []
    for path in sorted(PKG.rglob("*.py")):
        if path.relative_to(ROOT).as_posix() != OWNER:
            out.extend(_hits(path))
    return out


class SingleOwnerTest(unittest.TestCase):
    def test_no_module_but_the_owner_deletes_a_worktree(self):
        stray = [h for h in scan() if (h[0], h[1]) not in ALLOWED]
        self.assertEqual(stray, [], "worktree or branch deletion outside stile/worktree_state.py: route it through "
                                    "worktree_state.verdict/remove, or list it in ALLOWED with the reason it is safe "
                                    "(docs/review.md)")

    def test_every_allowed_entry_still_exists(self):
        live = {(h[0], h[1]) for h in scan()}
        self.assertEqual(sorted(set(ALLOWED) - live), [], "ALLOWED lists a deletion that is gone; drop the entry")

    def test_the_scan_sees_what_it_is_meant_to_see(self):
        with tempfile.TemporaryDirectory() as d:
            probe = Path(d, "probe.py")
            probe.write_text("import shutil, os\n"
                             "def a(p, run):\n    shutil.rmtree(p)\n    run(['git', 'worktree', 'remove', p])\n"
                             "    run('git', 'branch', '-D', 'x')\n    run('git -C d worktree prune')\n"
                             "    run('git', 'update-ref', '-d', 'r')\n    os.rmdir(p)\n", encoding="utf-8")
            kinds = [h[3] for h in _hits(probe, "stile/probe.py")]
        self.assertEqual(len(kinds), 6, kinds)

    def test_the_owner_module_is_the_one_that_deletes(self):
        owner = _hits(ROOT / OWNER)
        self.assertTrue(any("rmtree" in h[3] for h in owner) or any("worktree" in h[3] for h in owner), owner)


if __name__ == "__main__":
    unittest.main()
