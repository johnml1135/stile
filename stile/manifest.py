"""The repo manifest: `.stile/manifest.toml`, a repo's own rules (docs/adr/0007).

The manifest is optional: a repo without one has no seed and no declared tools. The land route is not in it: it is
who lands where on this machine, so `merge` stays in machine.toml. The manifest is read from origin/main with `git show`, so it needs a clone but no checkout, and a copy is cached under
the placement's state dir (`<state>/manifests/<repo>.toml`, keyed by the origin/main sha in `<repo>.key`; an empty file
means "origin/main has none"; a failure to read is never cached as "none"). `load()` reads
only the cache, so a hook or a shim never runs git for it. `refresh()` is the one place that reads origin/main; follow-main,
`stile manifest refresh`, heal and install call it. A manifest that fails validation leaves its repo with no seed and no
declared tools and a `manifest_error` that doctor reports (D-M1); it never stops stile from loading.
"""
from __future__ import annotations

import argparse
import dataclasses
import os
import re
import tomllib
from collections.abc import Mapping
from types import MappingProxyType

from . import cli, gitx, pathglob
from .errors import MachineError
from .machine import FollowMain, Incremental, Machine, Manifest, PLACEMENTS, Placement, RepoFacts, Tool, _Validator

MANIFEST_PATH = ".stile/manifest.toml"
COUNTERS = ("files", "msbuild-corecompile", "cargo-fresh")
_MODE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_TOOL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")


class _ManifestValidator(_Validator):
    def manifest(self, raw: dict, repo: RepoFacts) -> Manifest:
        t = self.table(raw, "", {"schema", "build", "seed", "tools", "worktree"}, ("schema",))
        if self.int_(t["schema"], "schema") != 1:
            self.fail("schema", "must be 1")
        modes = self.modes(t.get("build", {}))
        outputs, data = self.build_rules(t.get("build", {}))
        seed = self.seed(t["seed"], modes, repo) if "seed" in t else None
        incremental = self.incremental(t.get("build", {}), modes)
        tools = self.tools(t.get("tools", []))
        keep, clean = self.worktree_rules(t.get("worktree", {}))
        return Manifest(modes=MappingProxyType(modes), seed=seed, tools=tools, build_outputs=outputs, build_data=data,
                        incremental=incremental, worktree_keep=keep, worktree_clean=clean)

    def modes(self, v) -> dict[str, tuple[str, ...]]:
        build = self.table(v, "build", {"modes", "outputs", "data", "incremental"})
        raw = build.get("modes", {})
        if not isinstance(raw, dict):
            self.fail("build.modes", "must be a table of mode name = [argv]")
        out = {}
        for name, argv in raw.items():
            if not _MODE.match(name):
                self.fail(f"build.modes.{name}", "a mode name is letters, digits, '.', '_' or '-'")
            out[name] = self.strlist(argv, f"build.modes.{name}", nonempty=True)
        return out

    def incremental(self, v, modes: Mapping[str, tuple[str, ...]]) -> Incremental | None:
        """[build.incremental]: `command` (argv of the build), `counter` (files, msbuild-corecompile or cargo-fresh), `log` and
        `timeout_seconds` (1800) and `honours_hold`. Absent: the check runs the `build` mode when there is one, counting changed output files."""
        if "incremental" not in v:
            return None
        key = "build.incremental"
        t = self.table(v["incremental"], key, {"command", "counter", "log", "timeout_seconds", "honours_hold"}, ("command",))
        counter = self.get(t, "counter", key, lambda x, kk: self.str_(x, kk), "files")
        if counter not in COUNTERS:
            self.fail(f"{key}.counter", f"must be one of {', '.join(COUNTERS)}")
        log = self.get(t, "log", key, lambda x, kk: self.str_(x, kk), "")
        if log and counter != "msbuild-corecompile":
            self.fail(f"{key}.log", "applies only to the msbuild-corecompile counter")
        if log and (os.path.isabs(log) or ".." in log.replace("\\", "/").split("/")):
            self.fail(f"{key}.log", "must be a path inside the worktree")
        return Incremental(command=self.strlist(t["command"], f"{key}.command", nonempty=True), counter=counter, log=log,
                           timeout_seconds=self.get(t, "timeout_seconds", key, lambda x, kk: self.int_(x, kk, 60, 86400), 1800),
                           honours_hold=self.get(t, "honours_hold", key, lambda x, kk: x if isinstance(x, bool) else self.fail(kk, "must be true or false"), False))

    def build_rules(self, v) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """[build] outputs: plain directory names a removal may delete; [build] data: file name patterns that are never
        build output."""
        outputs = self.strlist(v["outputs"], "build.outputs") if "outputs" in v else ()
        data = self.strlist(v["data"], "build.data") if "data" in v else ()
        for i, o in enumerate(outputs):
            if not o or "/" in o or "\\" in o or any(c in o for c in "*?[") or o in (".", "..", ".git"):
                self.fail(f"build.outputs[{i}]", "must be a plain directory name (no path, no wildcard)")
        for i, d in enumerate(data):
            if not d or "/" in d or "\\" in d:
                self.fail(f"build.data[{i}]", "must be a file name pattern with no path")
        return tuple(outputs), tuple(data)

    def worktree_rules(self, v) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """[worktree] keep / clean: globs of ignored or untracked paths. A malformed glob fails the manifest (D-M1), never
        reads as "no rule": a dropped keep would let a removal delete what the repo said to keep."""
        t = self.table(v, "worktree", {"keep", "clean"})
        out = []
        for name in ("keep", "clean"):
            globs = self.strlist(t[name], f"worktree.{name}") if name in t else ()
            for i, g in enumerate(globs):
                if why := pathglob.problem(g):
                    self.fail(f"worktree.{name}[{i}]", f"{g!r} {why}")
            out.append(tuple(globs))
        return out[0], out[1]

    def seed(self, v, modes: Mapping[str, tuple[str, ...]], repo: RepoFacts) -> FollowMain:
        key = "seed"
        if "wsl" not in repo.placements:
            self.fail(key, f"seeds run on the wsl placement, which the machine file does not list for {repo.name}")
        t = self.table(v, key, {"producer", "worktree", "jobs", "producer_admits", "priority", "ignore_paths", "quiet_seconds", "max_stale_seconds"},
                       ("producer",))
        producer = self.str_(t["producer"], f"{key}.producer")
        if producer not in modes:
            self.fail(f"{key}.producer", f"names the build mode {producer!r}, which [build.modes] does not declare")
        worktree = self.get(t, "worktree", key, lambda x, kk: self.str_(x, kk, re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]*$"), "a plain folder name"), "seed-main")
        jobs = self.get(t, "jobs", key, lambda x, kk: self.int_(x, kk, 1, 64), 4)
        flags = {}
        for name in ("producer_admits", "priority"):
            flags[name] = t.get(name, False)
            if not isinstance(flags[name], bool):
                self.fail(f"{key}.{name}", "must be true or false")
        ignore = self.strlist(t["ignore_paths"], f"{key}.ignore_paths") if "ignore_paths" in t else ()
        quiet = self.get(t, "quiet_seconds", key, lambda x, kk: self.int_(x, kk, 0, 86400), 0)
        stale = self.get(t, "max_stale_seconds", key, lambda x, kk: self.int_(x, kk, 0, 7 * 86400), 0)
        for i, g in enumerate(ignore):
            if not g.strip("*/") or re.search(r"[\[\]{}]", g) or g.startswith("/"):
                self.fail(f"{key}.ignore_paths[{i}]", "must name a path; only `*`, `?` and `**` work as wildcards (no bare `**`, `[..]`, `{..}`, leading `/`)")
        if stale and stale < quiet:
            self.fail(f"{key}.max_stale_seconds", "must be at least quiet_seconds")
        return FollowMain(worktree=worktree, command=modes[producer], jobs=jobs, producer_admits=flags["producer_admits"],
                          seed_priority=flags["priority"], ignore_paths=tuple(ignore), quiet_seconds=quiet, max_stale_seconds=stale)

    def tools(self, v) -> tuple[Tool, ...]:
        if not isinstance(v, list):
            self.fail("tools", "must be an array of tables")
        out, seen = [], set()
        for i, raw in enumerate(v):
            k = f"tools[{i}]"
            t = self.table(raw, k, {"name", "why", "fix", "placements"}, ("name",))
            name = self.str_(t["name"], f"{k}.name", _TOOL, "an executable name, no path")
            if name in seen:
                self.fail(f"{k}.name", f"duplicate tool {name!r}")
            seen.add(name)
            note = re.compile(r"^[^\x00-\x1f]{1,300}$")
            out.append(Tool(name=name,
                            why=self.get(t, "why", k, lambda x, kk: self.str_(x, kk, note, "one line, at most 300 characters"), ""),
                            fix=self.get(t, "fix", k, lambda x, kk: self.str_(x, kk, note, "one line, at most 300 characters"), ""),
                            placements=self.get(t, "placements", k, lambda x, kk: self.subset(x, kk, PLACEMENTS), PLACEMENTS)))
        return tuple(out)


def parse(text: str, repo: RepoFacts) -> Manifest:
    """The manifest for `repo` from its file text; MachineError names the repo's manifest and the bad key."""
    source = f"{repo.name} {MANIFEST_PATH}"
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise MachineError(source, "file", f"is not valid TOML: {e}") from e
    return _ManifestValidator(source).manifest(raw, repo)


def with_manifest(repo: RepoFacts, text: str | None) -> RepoFacts:
    """`repo` carrying the facts its manifest text declares; blank or None text clears them."""
    base = dataclasses.replace(repo, follow_main=None, manifest=None, manifest_error="", manifest_unconfirmed=False,
                               worktree_rules_unknown=False)
    if not text or not text.strip():
        return base
    try:
        mf = parse(text, repo)
    except MachineError as e:
        try:
            declared = "worktree" in tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            declared = True  # unreadable: it may hold keep rules
        return dataclasses.replace(base, manifest_error=str(e), worktree_rules_unknown=declared)
    return dataclasses.replace(base, follow_main=mf.seed, manifest=mf)


def attach(m: Machine, texts: Mapping[str, str | None]) -> Machine:
    return dataclasses.replace(m, repos=tuple(with_manifest(r, texts.get(r.name)) if r.name in texts else r for r in m.repos))


# ---- the cache and origin/main ----
#
# Per repo, two files under <state>/manifests: `<repo>.toml` (the text; empty = origin/main has none) and `<repo>.key`,
# the origin/main sha the text was read at, or NO_ORIGIN when the clone has no origin/main yet. A failure to read is never
# cached as "no manifest": the previous text stays, and the repo counts as unconfirmed until a read succeeds.

NO_ORIGIN = "no-origin"
_SHA = re.compile(r"^[0-9a-f]{40}$")


def cache_dir(state: str) -> str:
    return os.path.join(state, "manifests")


def cache_file(state: str, repo: str) -> str:
    return os.path.join(cache_dir(state), f"{repo}.toml")


def key_file(state: str, repo: str) -> str:
    return os.path.join(cache_dir(state), f"{repo}.key")


def _read(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except (OSError, UnicodeDecodeError):
        return None


def read_cache(state: str, repo: str) -> str | None:
    """The cached text ("" = origin/main had none), or None when nothing was cached yet."""
    return _read(cache_file(state, repo))


def read_key(state: str, repo: str) -> str | None:
    key = _read(key_file(state, repo))
    return key.strip() if key else None


def confirmed(state: str, repo: str) -> bool:
    """True when the cached manifest (or its absence) was read from a real origin/main; install never turns a unit off otherwise.
    The key alone is not enough: the cache file must exist and parse, or the repo's seed is unknown, not absent."""
    if not _SHA.match(read_key(state, repo) or ""):
        return False
    text = read_cache(state, repo)
    if text is None:
        return False
    try:
        tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return False
    return True


def _write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.replace(tmp, path)


def write_cache(state: str, repo: str, text: str, key: str = NO_ORIGIN) -> None:
    _write(cache_file(state, repo), text)
    _write(key_file(state, repo), key)  # last: a half-written pair reads as unconfirmed


def refresh_status(m: Machine, p: Placement, repo: RepoFacts, state: str) -> tuple[RepoFacts, str]:
    """Re-read the repo's manifest at origin/<main> (`git rev-parse`, `ls-tree`, `show`; no checkout, no fetch).
    Returns the repo with its facts and "ok" (read or unchanged since the cached sha) or "unconfirmed" (no clone, no
    origin/main, or git failed: the cached copy stands and nothing is overwritten with an absence)."""
    cached = read_cache(state, repo.name)
    keep = repo if cached is None else with_manifest(repo, cached)  # nothing cached and nothing readable: the repo as it was given
    clone = repo.clone(m, p)
    ref = f"refs/remotes/origin/{repo.main}"
    if not os.path.isdir(clone):
        return dataclasses.replace(keep, manifest_unconfirmed=True), "unconfirmed"
    head = gitx.run_git(m, p, clone, "rev-parse", "--verify", "--quiet", ref + "^{commit}", check=False)
    if head.code != 0:
        if head.code == 1 and not head.err.strip():  # git says the ref does not exist: remember that, so load() does not ask again
            if read_key(state, repo.name) != NO_ORIGIN or cached is None:
                write_cache(state, repo.name, cached or "", NO_ORIGIN)
        return dataclasses.replace(keep, manifest_unconfirmed=True), "unconfirmed"
    sha = head.out.strip()
    if cached is not None and read_key(state, repo.name) == sha:
        return with_manifest(repo, cached), "ok"
    tree = gitx.run_git(m, p, clone, "ls-tree", "--name-only", sha, "--", MANIFEST_PATH, check=False)
    if tree.code != 0:
        return dataclasses.replace(keep, manifest_unconfirmed=True), "unconfirmed"
    text = ""
    if tree.out.strip():
        shown = gitx.run_git(m, p, clone, "show", f"{sha}:{MANIFEST_PATH}", check=False)
        if shown.code != 0:
            return dataclasses.replace(keep, manifest_unconfirmed=True), "unconfirmed"
        text = shown.out
    write_cache(state, repo.name, text, sha)
    return with_manifest(repo, text), "ok"


def refresh(m: Machine, p: Placement, repo: RepoFacts, state: str) -> RepoFacts:
    return refresh_status(m, p, repo, state)[0]


def refresh_machine(m: Machine, p: Placement, state: str) -> tuple[Machine, list[str]]:
    """Refresh every repo this placement lists. Returns the machine with the new facts and the names that could not be confirmed."""
    out, bad = [], []
    for r in m.repos:
        if p not in r.placements:
            out.append(r)
            continue
        try:
            r, status = refresh_status(m, p, r, state)
        except OSError:
            status = "unconfirmed"
        if status != "ok":
            bad.append(r.name)
        out.append(r)
    return dataclasses.replace(m, repos=tuple(out)), bad


def attach_cached(m: Machine, p: Placement, state: str) -> Machine:
    """What load() does: the cached manifest of each repo; a repo never probed is probed once."""
    out = []
    for r in m.repos:
        text = read_cache(state, r.name)
        unconfirmed = p in r.placements and not confirmed(state, r.name)
        if text is None and p in r.placements:
            try:
                out.append(refresh(m, p, r, state))
            except OSError:  # an unwritable state dir: the repo has no manifest facts, doctor says why
                out.append(dataclasses.replace(with_manifest(r, None), manifest_unconfirmed=True))
            continue
        out.append(dataclasses.replace(with_manifest(r, text), manifest_unconfirmed=unconfirmed))
    return dataclasses.replace(m, repos=tuple(out))


# ---- stile manifest [show|refresh] [<repo>] ----

def _args(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("action", choices=("show", "refresh"))
    sub.add_argument("repo", nargs="?")


def cmd_manifest(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    from .paths import paths_for
    state = paths_for(p, os.environ).state
    repos = [m.repo(args.repo)] if args.repo else [r for r in m.repos if p in r.placements]
    rows, lines = {}, []
    for r in repos:
        if args.action == "refresh":
            r = refresh(m, p, r, state)
        rows[r.name] = r.manifest.to_json() if r.manifest else None
        what = r.manifest_error or (("seed" if r.follow_main else "no seed") + f", {len(r.manifest.tools)} tools" if r.manifest else "no manifest")
        lines.append(f"{r.name}: {what}")
    return {"repos": rows, "text": "\n".join(lines) + "\n"}


cli.register("manifest", _args, cmd_manifest)
