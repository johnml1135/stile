"""One owner for worktree deletion (epic #1, ADR 0009): no module but stile/worktree_state.py removes a worktree.

tests/scan_deletions.py reads every stile source file as an AST and finds code that deletes a folder or file
(shutil.rmtree, os.remove, os.unlink, os.rmdir, Path.unlink/rmdir, through aliases and dynamic getattr), runs `git
worktree remove` or `prune`, `git branch -D/-d`, `git update-ref -d/--stdin` (argv as lists, split strings or text), or
shells out to rm / Remove-Item. Each hit outside the owner must be in ALLOWED with a count and the reason it is not a
worktree or branch deletion, so adding one is a visible, reviewed change. It is a tripwire; review backs it up.
"""
import tempfile
import unittest
from collections import Counter
from pathlib import Path

from tests.scan_deletions import scan_source

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "stile"
OWNER = "stile/worktree_state.py"

_LEASE = "removes stile's own lease or state file (a single file under its state dir), never a worktree"
_TMP = "removes a temp or staging file or folder stile itself just created"
# (file, function, kind) -> (count, why it does not delete a worktree or a branch someone could miss)
ALLOWED = {
    ("stile/admit.py", "claim_release_lease", "os.remove"): (1, _LEASE),
    ("stile/admit.py", "read_leases", "os.remove"): (2, _LEASE),
    ("stile/admit.py", "release_lease", "os.remove"): (1, _LEASE),
    ("stile/admit.py", "release_seed_lease", "os.remove"): (1, _LEASE),
    ("stile/admit.py", "_record", "os.remove"): (1, _LEASE),
    ("stile/textfile.py", "write_metrics", "os.remove"): (1, _TMP),
    ("stile/runclass.py", "drop_live", "os.remove"): (1, "removes the Windows live-run marker file <state>/run-class/live/<run id> when the run ends or its process is gone: a stile state file, no worktree or branch"),
    ("stile/claudeupdate.py", "_atomic_write", "os.remove"): (1, _TMP),
    ("stile/claudeupdate.py", "prune", "os.remove"): (1, "removes one old Claude Code binary file under ~/.local/share/claude/versions that is neither the launcher's target, the one before it, a newer one, nor in any process's exe or maps (re-checked just before the delete): a downloaded binary, never a worktree or branch"),
    ("stile/ticket.py", "drop_ticket", "os.remove"): (1, "removes the admit queue's own wait ticket file, a stile state file"),
    ("stile/ticket.py", "read_tickets", "os.remove"): (1, "removes an expired or unreadable admit wait ticket file, a stile state file"),
    ("stile/heal.py", "heal_release_leases", "os.remove"): (1, "removes a release-blocker or seed-priority lease file of a dead holder: lease files, no worktree or branch"),
    ("stile/agents.py", "delete_stale_records", "os.remove"): (1, "removes one Claude session record file <config dir>/sessions/<pid>.json that stile agents classified stale-record (re-checked, logged with caller heal): a pid record, no worktree or branch"),
    ("stile/agents.py", "_write_json_atomic", "os.unlink"): (1, "removes the notify ledger writer's own failed temp file next to notified.json: a stile state file, no worktree or branch"),
    ("stile/adopt.py", "_orphan", "os.remove"): (1, "removes the .git pointer of adopt's own empty --no-checkout temp worktree"),
    ("stile/adopt.py", "_orphan", "rmtree"): (1, "removes adopt's own staging folder under .git/stile-tmp"),
    ("stile/adopt.py", "_retire", "update-ref delete"): (1, "update-ref -d of the old clone's branch after the same commit is saved at refs/stile-adopted/heads/<branch>; the worktree is moved to another clone, not deleted"),
    ("stile/adopt.py", "_verify", "dynamic getattr"): (1, "compares two Snapshot dataclasses field by field"),
    ("stile/adopt.py", "_windows_repair", "os.remove"): (1, "removes adopt's own '.stile-new' temp pointer or the admin dir's lock note it wrote"),
    ("stile/adopt.py", "rollback", "os.remove"): (1, "removes adopt's own '.stile-new' temp pointer"),
    ("stile/adopt.py", "rollback", "update-ref delete"): (1, "update-ref -d, guarded by the old value, of the branch this same adopt run created in the target clone; nothing else held it"),
    ("stile/disk_reclaim.py", "delete_entry", "os.remove"): (1, "removes one stale temp file in the user's temp folder that no live process holds, only while a disk is below warn_gb (ADR 0010): never a worktree"),
    ("stile/disk_reclaim.py", "delete_entry", "rmtree"): (1, "removes one stale temp folder (a folder holding a .git is never taken, so no worktree or checkout: those go through the worktree remover) while a disk is below warn_gb (ADR 0010)"),
    ("stile/disk_reclaim.py", "write_detail", "os.remove"): (1, "rotates stile's own reclaim-/cache-<name>-<time>.txt detail files under its state dir"),
    ("stile/trim.py", "_delete_target", "rmtree"): (1, "removes one folder, renamed aside first, that a glob in machine.toml `trim` named (a regenerable cache such as rust/target/*/incremental), found without following a symlink, holding no git-tracked file, inside a linked worktree that is not the root clone, the seed or kept, and that was idle (no process, lease or recent write) when checked just before: never a worktree (docs/worktree-trim.md)"),
    ("stile/cache_cap.py", "evict", "os.remove"): (1, "removes (only under a path that cache_cap.refusal accepted as the tool's own cache folder, never home or a checkout) one file unit (an sccache entry, a cargo .crate, a pip http entry) of a cache over its machine-file cap (ADR 0010): a cache, never a worktree"),
    ("stile/cache_cap.py", "evict", "rmtree"): (1, "removes one folder unit (a NuGet package version, a cargo src dir, a browser build) of a cache over its machine-file cap (ADR 0010): a cache, never a worktree"),
    ("stile/cache_cap.py", "evict", "os.rmdir"): (1, "removes the empty package folder an evicted NuGet version leaves behind; rmdir cannot remove a folder that holds anything (ADR 0010)"),
    ("stile/cpureport.py", "write_digest", "os.remove"): (1, "removes stile's own cpu-digest-<date>.txt/.json files older than 30 days from <state>/cpu-digest (exact name pattern): report files, no worktree or branch"),
    ("stile/doctor_hosts.py", "_agent_config", "worktree remove/prune"): (1, "asks codex's rules whether `git worktree prune` is forbidden; it runs nothing"),
    ("stile/doctor_hosts.py", "check_dw3", "git command text"): (1, "asks the guard whether `git worktree prune` is blocked; it runs nothing"),
    ("stile/doctor_hosts.py", "check_dw3", "worktree remove/prune"): (1, "asks the guard whether `git worktree prune` is blocked; it runs nothing"),
    ("stile/follow.py", "_remove", "os.remove"): (1, "removes follow-main's own marker or status file"),
    ("stile/follow.py", "render_status", "worktree dynamic subcommand"): (1, "a label and value pair in a status table"),
    ("stile/guard/state.py", "save", "os.remove"): (1, _TMP),
    ("stile/heal.py", "heal_admit_leases", "os.remove"): (1, _LEASE),
    ("stile/heal.py", "heal_dotnet_tool_cache", "os.remove"): (1, "removes a stale dotnet tool cache file"),
    ("stile/heal.py", "heal_lock_files", "os.remove"): (1, "removes an index.lock or HEAD.lock a dead git left, found through worktree_state.git_locks"),
    ("stile/install.py", "_install_skill", "os.rmdir"): (1, "removes the empty folder mkdtemp made for stile's own skill copy"),
    ("stile/install.py", "_install_skill", "rmtree"): (2, "removes stile's own skill folder and its staging folder"),
    ("stile/install.py", "_replace", "os.remove"): (1, _TMP),
    ("stile/install.py", "_sweep_skill_temps", "rmtree"): (1, "sweeps stile's own skill staging folders"),
    ("stile/install.py", "_write", "os.remove"): (1, _TMP),
    ("stile/install.py", "remove_stale", "os.remove"): (1, "removes a file stile installed earlier"),
    ("stile/machine.py", "_derive_enforcers", "dynamic getattr"): (1, "reads boolean predicates off a dataclass"),
    ("stile/machine.py", "_jsonable", "dynamic getattr"): (1, "reads dataclass fields for JSON"),
    ("stile/install.py", "_retire", "os.remove"): (1, "removes the unit files stile itself wrote for a unit no list declares any more"),
    ("stile/manifest.py", "seed", "worktree dynamic subcommand"): (1, "a key name and its default in the manifest validator"),
    ("stile/manifest.py", "manifest", "worktree dynamic subcommand"): (1, "a key name and its default in the manifest validator"),
    ("stile/manifest.py", "worktree_rules", "worktree dynamic subcommand"): (1, "a key name and its default in the manifest validator"),
    ("stile/notice.py", "clear", "os.remove"): (1, "removes stile's own notice file"),
    ("stile/seedcheck.py", "measure", "os.unlink"): (1, "removes the temp text log a binlog replay made"),
    ("stile/seedcheck.py", "noop_check", "os.unlink"): (1, "removes the build's temp output file"),
    ("stile/seedcheck.py", "replay_binlog", "os.unlink"): (1, "removes its own empty temp log after a failed replay"),
    ("stile/seedcheck.py", "run_build", "os.unlink"): (1, "removes its own temp output file when the build could not start"),
    ("stile/twin.py", "_remove_local", "update-ref delete"): (1, "update-ref -d of a twin's own refs/stile/twin/<sha> ref, a stile ref and no branch; the twin's worktree goes through worktrees.remove_worktree"),
    ("stile/twin.py", "new_twin", "update-ref delete"): (1, "update-ref -d of a twin's own refs/stile/twin/<sha> ref on rollback, a stile ref and no branch"),
}


def scan() -> Counter:
    counts: Counter = Counter()
    for path in sorted(PKG.rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        if rel != OWNER:
            for hit in scan_source(path.read_text(encoding="utf-8"), rel):
                counts[(hit[0], hit[1], hit[3])] += 1
    return counts


class SingleOwnerTest(unittest.TestCase):
    def test_no_module_but_the_owner_deletes_a_worktree(self):
        stray = {k: n for k, n in scan().items() if k not in ALLOWED}
        self.assertEqual(stray, {}, "deletion outside stile/worktree_state.py: route it through worktree_state."
                                    "verdict/remove, or list it in ALLOWED with the reason it is safe (docs/review.md)")

    def test_allowed_counts_are_exact(self):
        counts = scan()
        wrong = {k: (counts.get(k, 0), n) for k, (n, _) in ALLOWED.items() if counts.get(k, 0) != n}
        self.assertEqual(wrong, {}, "ALLOWED lists a deletion that changed or went; (found, listed)")

    def test_the_owner_module_is_the_one_that_deletes(self):
        hits = scan_source((ROOT / OWNER).read_text(encoding="utf-8"), OWNER)
        self.assertIn("rmtree", {h[3] for h in hits})

    def test_the_scan_catches_every_evasion_the_review_found(self):
        probe = '''
import shutil, os, subprocess
from shutil import rmtree as nuke
def a(p, run, sub):
    nuke(p)
    rm = shutil.rmtree; rm(p)
    getattr(shutil, "rm" + "tree")(p)
    args = ["worktree", "remove", "--force", p]
    run(*args)
    run("worktree", sub, p)
    subprocess.run(["rm", "-rf", p])
    subprocess.run(["powershell", "-c", f"Remove-Item -Recurse -Force {p}"])
    for r, ds, fs in os.walk(p):
        for f in fs: os.unlink(os.path.join(r, f))
    run("branch", "-Df", "x")
    run("update-ref", "--stdin", input="delete refs/heads/x\\n")
    run("git worktree remove " + p)
'''
        lines = {h[2]: h[3] for h in scan_source(probe, "stile/probe.py")}
        for line, what in {5: "rmtree", 6: "rmtree", 7: "dynamic getattr", 8: "worktree remove/prune",
                           10: "worktree dynamic subcommand", 11: "shell removal", 12: "shell removal",
                           14: "os.unlink", 15: "branch delete", 16: "update-ref delete",
                           17: "git command text"}.items():
            self.assertIn(line, lines, f"line {line} ({what}) was not found: {sorted(lines.items())}")
        self.assertEqual(lines[14], "os.unlink")

    def test_more_spellings(self):
        probe = '''
import os as o
from pathlib import Path
import subprocess as sp
def a(p, q):
    o.remove(p)
    Path(p).unlink()
    q.rmdir()
    sp.run(["git", "-C", p, "branch", "--delete", "x"])
    sp.run(["git", "update-ref", "-d", "r"])
    sp.run("git branch -D x", shell=True)
'''
        got = {h[2] for h in scan_source(probe, "stile/probe.py")}
        self.assertEqual(got, {6, 7, 8, 9, 10, 11})


if __name__ == "__main__":
    unittest.main()
