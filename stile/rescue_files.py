"""Saving a worktree's loose files before it is deleted, and proving every one was saved.

A file git would lose with the tree (modified, untracked, or ignored but not build output) can go into a rescue commit
only if it is a readable regular file or symlink no bigger than the limit. Anything else cannot be saved: the removal
refuses (`rescue-incomplete`, never overridable) so nothing is deleted that no copy holds. Saving large files is out of
scope; refusing is the rule.
"""
from __future__ import annotations

import os
import stat
import tempfile
from dataclasses import dataclass

from . import gitx
from .errors import GitError, Refused
from .machine import Machine, Placement

DEFAULT_MAX_BYTES = 90 * 1024 * 1024  # a rescue commit has to stay pushable
LIMIT_ENV = "STILE_RESCUE_MAX_BYTES"
_GIT_TIMEOUT_S = 600


def max_bytes() -> int:
    try:
        return int(os.environ[LIMIT_ENV])
    except (KeyError, ValueError):
        return DEFAULT_MAX_BYTES


@dataclass(frozen=True, slots=True)
class Unsaveable:
    path: str  # relative, "/" separated
    size: int | None
    why: str  # "over the limit" | "not a regular file" | "unreadable"

    def text(self) -> str:
        size = f" ({self.size / 1048576:.1f} MB)" if self.size is not None else ""
        return f"{self.path}{size}: {self.why}"


def _z(r) -> list[str] | None:
    return None if r is None else [x for x in r.out.split("\0") if x]


def _git(m, p, cwd, *args, env=None):
    try:
        r = gitx.run_git(m, p, cwd, *args, timeout_s=_GIT_TIMEOUT_S, check=False, env=env)
    except GitError:
        return None
    return None if r.timed_out or r.code != 0 else r


def files_at_risk(m: Machine, p: Placement, path: str, ignored_work: tuple[str, ...] | None) -> list[str] | None:
    """Every file the removal would destroy that is work: tracked files that differ from HEAD, untracked files, and the
    ignored work paths (a directory is walked). Relative, "/" separated, sorted. None when git could not say."""
    if ignored_work is None:
        return None
    out: set[str] = set()
    st = _z(_git(m, p, path, "status", "--porcelain=v1", "-z", "--untracked-files=all", env={"GIT_OPTIONAL_LOCKS": "0"}))
    if st is None:  # the same read the dirty count makes: it leaves the index and its idle clock alone
        return None
    skip = False
    for rec in st:
        if skip:  # a rename or copy carries its source as the next record
            skip = False
            continue
        xy, name = rec[:2], rec[3:]
        skip = "R" in xy or "C" in xy
        if os.path.lexists(os.path.join(path, name)):  # a deleted tracked file leaves nothing to lose
            out.add(name)
    for x in ignored_work:
        full = os.path.join(path, x.rstrip("/"))
        if x.endswith("/") and os.path.isdir(full) and not os.path.islink(full):
            for root, dirs, files in os.walk(full):
                for f in files:
                    out.add(os.path.relpath(os.path.join(root, f), path).replace(os.sep, "/"))
                for d in dirs:
                    if os.path.islink(os.path.join(root, d)):
                        out.add(os.path.relpath(os.path.join(root, d), path).replace(os.sep, "/"))
        else:
            out.add(x.rstrip("/"))
    return sorted(out)


def unsaveable(path: str, files: list[str], limit: int | None = None) -> list[Unsaveable]:
    """The files among `files` that a rescue commit cannot hold."""
    limit = max_bytes() if limit is None else limit
    bad = []
    for rel in files:
        full = os.path.join(path, rel)
        try:
            st = os.lstat(full)
        except FileNotFoundError:
            continue  # gone since listed: nothing to lose
        except OSError:
            bad.append(Unsaveable(rel, None, "unreadable"))
            continue
        if stat.S_ISLNK(st.st_mode):
            continue  # saved as the link itself
        if stat.S_ISDIR(st.st_mode):
            continue  # an empty or nested directory holds no file of its own; nested repos have their own blockers
        if not stat.S_ISREG(st.st_mode):
            bad.append(Unsaveable(rel, None, "not a regular file"))
        elif st.st_size > limit:
            bad.append(Unsaveable(rel, st.st_size, f"over the {limit / 1048576:.0f} MB rescue limit"))
        elif not os.access(full, os.R_OK):
            bad.append(Unsaveable(rel, st.st_size, "unreadable"))
    return bad


def refusal_text(path: str, bad: list[Unsaveable]) -> str:
    shown = "; ".join(b.text() for b in bad[:10]) + (f"; and {len(bad) - 10} more" if len(bad) > 10 else "")
    return (f"{path} holds {len(bad)} file(s) a rescue cannot save, and removing it would destroy them: {shown}. "
            "Move them out of the worktree or back them up, then remove it; --force does not override this")


def save(m: Machine, p: Placement, path: str, head: str | None, files: list[str], ref_base: str) -> tuple[str, int]:
    """Commit `files` (on top of `head`) with a private index, point a new ref at the commit, and check the commit's tree
    lists every one of them. Returns (ref, count). Raises Refused, with nothing deleted yet, if any step fails or a file
    is missing from the commit. The ref name carries the tree sha, so it never replaces an earlier rescue."""
    tmp = tempfile.TemporaryDirectory(prefix="stile-rescue-index-")  # the private index lives, and goes, in here
    env = {"GIT_INDEX_FILE": os.path.join(tmp.name, "index"), "GIT_OPTIONAL_LOCKS": "0",
           "GIT_AUTHOR_NAME": "stile", "GIT_AUTHOR_EMAIL": "stile@localhost",
           "GIT_COMMITTER_NAME": "stile", "GIT_COMMITTER_EMAIL": "stile@localhost"}
    try:
        def need(*args, stdin=None):
            try:
                r = gitx.run_git(m, p, path, *args, timeout_s=_GIT_TIMEOUT_S, check=False, env=env, stdin=stdin)
            except GitError as e:
                raise Refused(f"{path}: rescue failed ({e}); nothing was removed") from e
            if r.timed_out or r.code != 0:
                raise Refused(f"{path}: rescue failed (git {args[0]}: {(r.err or r.out).strip()[:200]}); nothing was removed")
            return r
        if head:
            need("read-tree", head)
        listing = "\0".join(files).encode("utf-8", "surrogateescape") + b"\0"
        need("add", "-f", "--pathspec-from-file=-", "--pathspec-file-nul", stdin=listing)
        tree = need("write-tree").out.strip()
        msg = f"stile rescue of {os.path.basename(path.rstrip('/' + os.sep))}: {len(files)} file(s)"
        commit = need("commit-tree", tree, *(("-p", head) if head else ()), "-m", msg).out.strip()
        saved = need("ls-tree", "-r", "-z", "--name-only", commit).out.split("\0")
        have = set(saved)
        missing = [f for f in files if f not in have]
        if missing:
            raise Refused(f"{path}: the rescue commit lacks {len(missing)} file(s) ({', '.join(missing[:5])}); "
                          "nothing was removed")
        ref = f"{ref_base}-files-{tree[:12]}"
        r = gitx.run_git(m, p, path, "update-ref", ref, commit, "", check=False)
        if r.code != 0 and (_git(m, p, path, "rev-parse", "--verify", "--quiet", ref) or r).out.strip() != commit:
            # the same tree was saved before under this name: that commit holds the same files
            prior = _git(m, p, path, "rev-parse", "--verify", "--quiet", f"{ref}^{{tree}}")
            if prior is None or prior.out.strip() != tree:
                raise Refused(f"{path}: could not save the rescue commit at {ref}; nothing was removed")
        return ref, len(files)
    finally:
        tmp.cleanup()
