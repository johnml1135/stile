"""Saving a worktree's loose files before it is deleted, and proving every one was saved.

A file git would lose with the tree (modified, untracked, or ignored but not build output) can go into a rescue commit
only if it is a readable regular file or symlink no bigger than the limit. Anything else cannot be saved: the removal
refuses (`rescue-incomplete`, never overridable) so nothing is deleted that no copy holds. Saving large files is out of
scope; refusing is the rule.
"""
from __future__ import annotations

import hashlib
import os
import stat
import tempfile
from dataclasses import dataclass

from . import gitx
from .errors import GitError, Refused
from .machine import Machine, Placement

DEFAULT_MAX_BYTES = 90 * 1024 * 1024  # a rescue commit has to stay pushable
LIMIT_ENV = "STILE_RESCUE_MAX_BYTES"
DEFAULT_MAX_TOTAL = 2 * 1024 * 1024 * 1024  # all the files of one rescue together: loose objects must not fill the disk
TOTAL_ENV = "STILE_RESCUE_MAX_TOTAL_BYTES"
_GIT_TIMEOUT_S = 600
# The objects and the ref are flushed to disk before anything is deleted (a crash must not leave torn rescue files).
FSYNC = ("-c", "core.fsync=all", "-c", "core.fsyncMethod=fsync")


def max_bytes() -> int:
    try:
        return int(os.environ[LIMIT_ENV])
    except (KeyError, ValueError):
        return DEFAULT_MAX_BYTES


def max_total() -> int:
    try:
        return int(os.environ[TOTAL_ENV])
    except (KeyError, ValueError):
        return DEFAULT_MAX_TOTAL


def _show(name: str) -> str:
    """A name safe to print: bytes that are not valid text show as escapes."""
    return name.encode("utf-8", "backslashreplace").decode("utf-8")


@dataclass(frozen=True, slots=True)
class Unsaveable:
    path: str  # relative, "/" separated
    size: int | None
    why: str  # "over the limit" | "not a regular file" | "unreadable" | "unreadable directory" | "name cannot be read"

    def text(self) -> str:
        size = f" ({self.size / 1048576:.1f} MB)" if self.size is not None else ""
        return f"{_show(self.path)}{size}: {self.why}"


def _names(r) -> list[str] | None:
    """The NUL-separated names of a raw git result, decoded the way the file system spells them (surrogateescape)."""
    return None if r is None else [x for x in os.fsdecode(r.raw).split("\0") if x]


def _git(m, p, cwd, *args, env=None, raw=False):
    try:
        r = gitx.run_git(m, p, cwd, *args, timeout_s=_GIT_TIMEOUT_S, check=False, env=env, raw=raw)
    except GitError:
        return None
    return None if r.timed_out or r.code != 0 else r


def files_at_risk(m: Machine, p: Placement, path: str, ignored_work: tuple[str, ...] | None
                  ) -> tuple[list[str], list[str], list[Unsaveable], list[str]] | None:
    """What the removal would destroy that is work: (files, embedded repos, problems). `files` are tracked files that
    differ from HEAD, untracked files, and the ignored work paths (a directory is walked); `embedded` are untracked
    directories that hold a git repo (judged by the caller, never saved here); `problems` are names or directories that
    could not be read at all; the fourth list names tracked files hidden from status (assume-unchanged or skip-worktree)
    whose bytes differ from the index, which are in `files` too. Relative, "/" separated, sorted. None when git could not say."""
    if ignored_work is None:
        return None
    out: set[str] = set()
    embedded: list[str] = []
    bad: list[Unsaveable] = []
    st = _names(_git(m, p, path, *gitx.STATUS_ALL, env={"GIT_OPTIONAL_LOCKS": "0"},
                     raw=True))
    if st is None:  # the same read the dirty count makes: it leaves the index and its idle clock alone
        return None
    skip = False
    for rec in st:
        if skip:  # a rename or copy carries its source as the next record
            skip = False
            continue
        xy, name = rec[:2], rec[3:]
        skip = "R" in xy or "C" in xy
        full = os.path.join(path, name.rstrip("/"))
        if name.endswith("/"):  # an untracked directory git does not enter: an embedded repo
            embedded.append(name.rstrip("/"))
        elif os.path.lexists(full):
            out.add(name)
        elif "D" not in xy:  # git listed it and it is not there under that name
            bad.append(Unsaveable(name, None, "name cannot be read"))

    def walk_error(e: OSError) -> None:
        bad.append(Unsaveable(os.path.relpath(e.filename or path, path).replace(os.sep, "/"), None, "unreadable directory"))
    for x in ignored_work:
        full = os.path.join(path, x.rstrip("/"))
        if x.endswith("/") and os.path.isdir(full) and not os.path.islink(full):
            for root, dirs, files in os.walk(full, onerror=walk_error):
                for f in files:
                    out.add(os.path.relpath(os.path.join(root, f), path).replace(os.sep, "/"))
                for d in dirs:
                    if os.path.islink(os.path.join(root, d)):
                        out.add(os.path.relpath(os.path.join(root, d), path).replace(os.sep, "/"))
        elif os.path.lexists(full):
            out.add(x.rstrip("/"))
        else:
            bad.append(Unsaveable(x, None, "name cannot be read"))
    hidden = _hidden_changes(m, p, path)
    if hidden is None:
        return None
    out.update(hidden)
    return sorted(out), sorted(embedded), bad, sorted(hidden)


def _hidden_changes(m: Machine, p: Placement, path: str) -> list[str] | None:
    """Tracked files marked assume-unchanged (lowercase tag in `ls-files -v`) or skip-worktree (`S`), which `git status`
    never reports, whose raw bytes differ from the index blob. A file git hides and that is absent is not a change."""
    r = _git(m, p, path, *gitx.SAFETY, "ls-files", "-v", "-z", env={"GIT_OPTIONAL_LOCKS": "0"}, raw=True)
    if r is None:
        return None
    hidden = [rec[2:] for rec in os.fsdecode(r.raw).split("\0") if rec and (rec[0].islower() or rec[0] in "S")]
    if not hidden:
        return []
    r = _git(m, p, path, *gitx.SAFETY, "ls-files", "-s", "-z", env={"GIT_OPTIONAL_LOCKS": "0"}, raw=True)
    if r is None:
        return None
    index = {}
    for rec in os.fsdecode(r.raw).split("\0"):
        if rec:
            meta, _, name = rec.partition("\t")
            mode, sha, _stage = meta.split(" ")
            index[name] = (mode, sha)
    present = [h for h in hidden if h in index and os.path.lexists(os.path.join(path, h))
               and not os.path.isdir(os.path.join(path, h))]
    if not present:
        return []
    try:
        now = hash_files(m, p, path, present)
    except Refused:
        return present  # cannot be read: treat as changed, so the removal saves it or refuses
    return [h for h in present if now[h][1] != index[h][1] or (os.name != "nt" and now[h][0] != index[h][0])]


def unsaveable(path: str, files: list[str], limit: int | None = None) -> list[Unsaveable]:
    """The files among `files` that a rescue commit cannot hold."""
    limit = max_bytes() if limit is None else limit
    bad = []
    total = 0
    for rel in files:
        full = os.path.join(path, rel)
        try:
            os.fsencode(full)  # a name that cannot be turned back into bytes cannot be passed to git by name
            st = os.lstat(full)
        except FileNotFoundError:
            continue  # gone since listed: nothing to lose
        except (OSError, UnicodeEncodeError):
            bad.append(Unsaveable(rel, None, "unreadable"))
            continue
        if stat.S_ISLNK(st.st_mode):
            continue  # saved as the link itself
        if stat.S_ISDIR(st.st_mode):
            continue  # a submodule's gitlink: its changes are judged as a nested repo's
        if not stat.S_ISREG(st.st_mode):
            bad.append(Unsaveable(rel, None, "not a regular file"))
        elif st.st_size > limit:
            bad.append(Unsaveable(rel, st.st_size, f"over the {limit / 1048576:.0f} MB rescue limit"))
        elif not os.access(full, os.R_OK):
            bad.append(Unsaveable(rel, st.st_size, "unreadable"))
        else:
            total += st.st_size
    if total > max_total():
        bad.append(Unsaveable("(all the files together)", total, f"over the {max_total() / 1048576:.0f} MB total rescue limit"))
    return bad


def refusal_text(path: str, bad: list[Unsaveable]) -> str:
    shown = "; ".join(b.text() for b in bad[:10]) + (f"; and {len(bad) - 10} more" if len(bad) > 10 else "")
    return (f"{path} holds {len(bad)} file(s) a rescue cannot save, and removing it would destroy them: {shown}. "
            "Move them out of the worktree or back them up, then remove it; --force does not override this")


def _mode(st_mode: int) -> str:
    return "120000" if stat.S_ISLNK(st_mode) else "100755" if st_mode & 0o111 and os.name != "nt" else "100644"


def _algo(m: Machine, p: Placement, repo: str) -> str:
    """The repo's object hash ("sha1" or "sha256"). A wrong guess only makes the ids differ from git's, which refuses."""
    r = _git(m, p, repo, "rev-parse", "--show-object-format")
    return "sha256" if r is not None and r.out.strip() == "sha256" else "sha1"


def blob_id(data: bytes, algo: str = "sha1") -> str:
    """The id git gives a blob of exactly these bytes: the hash of "blob <len>" NUL and the bytes. Computed here, never by
    asking git to read a path, so no name parsing (a trailing CR, a newline, a leading dash) can change which bytes count."""
    h = hashlib.new(algo)
    h.update(b"blob %d\0" % len(data))
    h.update(data)
    return h.hexdigest()


def _read(dirpath: str, name: str) -> tuple[str, bytes]:
    """(mode, raw bytes) of a file, or of a symlink's target text with mode 120000. Raises Refused when it cannot be read."""
    full = os.path.join(dirpath, name)
    try:
        st = os.lstat(full)
        if stat.S_ISLNK(st.st_mode):
            return "120000", os.fsencode(os.readlink(full))
        if not stat.S_ISREG(st.st_mode):
            raise Refused(f"{dirpath}: {_show(name)} is not a regular file; nothing was removed")
        with open(full, "rb") as f:
            data = f.read()
    except OSError as e:
        raise Refused(f"{dirpath}: {_show(name)} cannot be read ({e.strerror}); nothing was removed") from e
    return _mode(st.st_mode), data


def hash_files(m: Machine, p: Placement, dirpath: str, files: list[str], *, write: bool = False,
               env=None, repo: str | None = None) -> dict[str, tuple[str, str]]:
    """{name: (mode, blob id)} of each file's raw bytes (no eol conversion, no clean filter), a symlink as its target text
    with mode 120000. The id is computed here from the bytes. With write each blob is also stored by `git hash-object -w
    --no-filters --stdin` fed those same bytes, and git's answer must equal the computed id. A file that cannot be read,
    or a git failure or disagreement, raises Refused: the caller has deleted nothing yet."""
    algo = _algo(m, p, repo or dirpath)
    out: dict[str, tuple[str, str]] = {}
    for name in files:
        mode, data = _read(dirpath, name)
        sha = blob_id(data, algo)
        if write:
            try:
                r = gitx.run_git(m, p, repo or dirpath, *FSYNC, "hash-object", "-w", "--no-filters", "--stdin",
                                 timeout_s=_GIT_TIMEOUT_S, check=False, env=env, stdin=data)
            except GitError as e:
                raise Refused(f"{dirpath}: hashing failed ({e}); nothing was removed") from e
            if r.timed_out:
                raise Refused(f"{dirpath}: saving {_show(name)} timed out; nothing was removed")
            if r.code != 0 or r.out.strip() != sha:
                raise Refused(f"{dirpath}: git stored {_show(name)} as {r.out.strip()[:12] or '?'}, not the {sha[:12]} its "
                              f"bytes hash to ({(r.err or '').strip()[:100]}); nothing was removed")
        out[name] = (mode, sha)
    return out


def _tree_entries(m, p, path, commit, env=None) -> dict[str, tuple[str, str]]:
    r = _git(m, p, path, "ls-tree", "-r", "-z", commit, env=env, raw=True)
    if r is None:
        raise Refused(f"{path}: could not read the rescue commit's tree; nothing was removed")
    ents = {}
    for rec in os.fsdecode(r.raw).split("\0"):
        if rec:
            meta, _, name = rec.partition("\t")
            mode, _typ, sha = meta.split(" ")
            ents[name] = (mode, sha)
    return ents


def compare(m: Machine, p: Placement, dirpath: str, commit: str, files: list[str], repo: str | None = None) -> list[str]:
    """Names among `files` whose bytes now in `dirpath` differ from, or are missing in, the blob of `commit`. `repo` is
    where git runs (default `dirpath`; a tree already moved aside is read from the clone)."""
    tree = _tree_entries(m, p, repo or dirpath, commit)
    now = hash_files(m, p, dirpath, files, repo=repo)
    return [f for f in files if tree.get(f) != now[f]]


def verify(m: Machine, p: Placement, dirpath: str, commit: str, files: list[str], repo: str | None = None) -> None:
    """Raise Refused unless every file in `dirpath` is, byte for byte, the blob the rescue commit holds."""
    bad = compare(m, p, dirpath, commit, files, repo)
    if bad:
        raise Refused(f"{dirpath}: {len(bad)} file(s) differ from the rescue commit or changed since it was made "
                      f"({', '.join(_show(x) for x in bad[:5])}); nothing was removed")


def index_differs(m: Machine, p: Placement, path: str, head: str | None) -> bool:
    """Does the worktree's own index hold anything other than HEAD's tree? Raises Refused when git cannot say."""
    if not head:
        return False
    try:
        r = gitx.run_git(m, p, path, *gitx.SAFETY, "diff", "--cached", "--quiet", head, timeout_s=_GIT_TIMEOUT_S, check=False,
                         env={"GIT_OPTIONAL_LOCKS": "0"})
    except GitError as e:
        raise Refused(f"{path}: could not read its index ({e}); nothing was removed") from e
    if r.timed_out or r.code not in (0, 1):
        raise Refused(f"{path}: could not compare its index with HEAD; nothing was removed")
    return r.code == 1


def savable(path: str, files: list[str]) -> list[str]:
    """`files` without gitlink directories (a submodule is judged as a nested repo, never saved here)."""
    return [f for f in files if os.path.islink(os.path.join(path, f)) or not os.path.isdir(os.path.join(path, f))]


def save(m: Machine, p: Placement, path: str, head: str | None, files: list[str], ref_base: str) -> tuple[str, int, str]:
    """Store the raw bytes of `files` as blobs, build a commit (on top of `head`) from a private index, point a new ref at
    it, and check each file's bytes against the commit's blob. Returns (ref, count, commit). Raises Refused, with nothing
    deleted yet, if any step fails or any file differs. The ref name carries the tree sha, so it never replaces an earlier
    rescue."""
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
                raise Refused(f"{path}: rescue failed (git: {(r.err or r.out).strip()[:200]}); nothing was removed")
            return r
        idx_tree = idx_commit = None
        unmerged = _git(m, p, path, *gitx.SAFETY, "ls-files", "-u", "-z", raw=True)
        if unmerged is None:
            raise Refused(f"{path}: could not read its index; nothing was removed")
        extra = []  # the other side of an unfinished merge, cherry-pick or revert stays reachable
        for name in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD"):
            got = _git(m, p, path, "rev-parse", "--verify", "--quiet", f"{name}^{{commit}}")
            if got is not None and got.out.strip():
                extra.append(got.out.strip())
        if not unmerged.raw and index_differs(m, p, path, head):
            # like git stash: the staged state is committed first, so every staged blob is reachable from the rescue ref
            own = {"GIT_OPTIONAL_LOCKS": "0", **{k: v for k, v in env.items() if k.startswith("GIT_") and "INDEX" not in k}}
            r = gitx.run_git(m, p, path, "write-tree", check=False, env=own)
            if r.code != 0:
                raise Refused(f"{path}: could not save its index ({(r.err or r.out).strip()[:200]}); nothing was removed")
            idx_tree = r.out.strip()
            r = gitx.run_git(m, p, path, *FSYNC, "commit-tree", idx_tree, "-p", head, "-m", "stile rescue: the staged index",
                             check=False, env=own)
            if r.code != 0:
                raise Refused(f"{path}: could not commit its index ({(r.err or r.out).strip()[:200]}); nothing was removed")
            idx_commit = r.out.strip()
        if head:
            need("read-tree", head)
        if over := unsaveable(path, files):  # a file may have grown since it was listed
            raise Refused(refusal_text(path, over) + "; nothing was removed")
        hashed = hash_files(m, p, path, files, write=True, env=env)
        info = b"".join(f"{mode} {sha}\t".encode() + os.fsencode(name) + b"\0" for name, (mode, sha) in hashed.items())
        if info:
            need("update-index", "--add", "-z", "--index-info", stdin=info)
        tree = need("write-tree").out.strip()
        msg = f"stile rescue of {os.path.basename(path.rstrip('/' + os.sep))}: {len(files)} file(s)"
        commit = need(*FSYNC, "commit-tree", tree, *(("-p", idx_commit or head) if (idx_commit or head) else ()),
                         *(a for x in dict.fromkeys(extra) if x != (idx_commit or head) for a in ("-p", x)), "-m", msg).out.strip()
        if idx_commit:  # the index must still be what was committed
            again = gitx.run_git(m, p, path, "write-tree", check=False, env={"GIT_OPTIONAL_LOCKS": "0"})
            if again.code != 0 or again.out.strip() != idx_tree:
                raise Refused(f"{path}: its index changed while the rescue was made; nothing was removed")
        bad = compare(m, p, path, commit, files)
        if bad:
            raise Refused(f"{path}: the rescue commit lacks or differs on {len(bad)} file(s) "
                          f"({', '.join(_show(x) for x in bad[:5])}); nothing was removed")
        ref = f"{ref_base}-files-{tree[:12]}" + (f"-idx-{idx_tree[:12]}" if idx_tree else "")
        r = gitx.run_git(m, p, path, *FSYNC, "update-ref", ref, commit, "", check=False)
        if r.code != 0 and (_git(m, p, path, "rev-parse", "--verify", "--quiet", ref) or r).out.strip() != commit:
            # the same tree was saved before under this name: that commit holds the same files
            prior = _git(m, p, path, "rev-parse", "--verify", "--quiet", f"{ref}^{{tree}}")
            if prior is None or prior.out.strip() != tree:
                raise Refused(f"{path}: could not save the rescue commit at {ref}; nothing was removed")
        return ref, len(files), commit
    finally:
        tmp.cleanup()
