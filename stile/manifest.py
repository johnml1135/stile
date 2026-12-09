"""The repo manifest: `.stile/manifest.toml`, a repo's own rules (docs/adr/0007).

The manifest is read from origin/main with `git show`, so it needs a clone but no checkout, and a copy is cached under
the placement's state dir (`<state>/manifests/<repo>.toml`; an empty file means "origin/main has none"). `load()` reads
only the cache, so a hook or a shim never runs git for it. `refresh()` is the one place that reads origin/main; follow-main,
`stile manifest refresh`, heal and install call it. A manifest that fails validation leaves its repo with no route and no
seed and a `manifest_error` that doctor reports (D-M1); it never stops stile from loading.
"""
from __future__ import annotations

import argparse
import dataclasses
import os
import re
import tomllib
from collections.abc import Mapping
from types import MappingProxyType

from . import cli, gitx
from .errors import MachineError
from .machine import FollowMain, Machine, Manifest, PLACEMENTS, Placement, RepoFacts, Tool, _Validator

MANIFEST_PATH = ".stile/manifest.toml"
_MODE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_TOOL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")
_ROUTES = ("pr", "windows", "wsl", "direct")


class _ManifestValidator(_Validator):
    def manifest(self, raw: dict, repo: RepoFacts) -> Manifest:
        t = self.table(raw, "", {"schema", "land", "build", "seed", "tools"}, ("schema", "land"))
        if self.int_(t["schema"], "schema") != 1:
            self.fail("schema", "must be 1")
        land = self.table(t["land"], "land", {"route"}, ("route",))
        route = land["route"]
        if route not in _ROUTES:
            self.fail("land.route", 'must be "pr", "windows", "wsl" or "direct"')
        if route not in ("pr", "direct") and route not in repo.placements:  # V3
            self.fail("land.route", f"V3: route = {route!r} but the machine file does not list that placement for {repo.name}")
        modes = self.modes(t.get("build", {}))
        seed = self.seed(t["seed"], modes, repo) if "seed" in t else None
        tools = self.tools(t.get("tools", []))
        return Manifest(route=route, modes=MappingProxyType(modes), seed=seed, tools=tools)

    def modes(self, v) -> dict[str, tuple[str, ...]]:
        build = self.table(v, "build", {"modes"})
        raw = build.get("modes", {})
        if not isinstance(raw, dict):
            self.fail("build.modes", "must be a table of mode name = [argv]")
        out = {}
        for name, argv in raw.items():
            if not _MODE.match(name):
                self.fail(f"build.modes.{name}", "a mode name is letters, digits, '.', '_' or '-'")
            out[name] = self.strlist(argv, f"build.modes.{name}", nonempty=True)
        return out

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
    base = dataclasses.replace(repo, merge=None, follow_main=None, manifest=None, manifest_error="")
    if not text or not text.strip():
        return base
    try:
        mf = parse(text, repo)
    except MachineError as e:
        return dataclasses.replace(base, manifest_error=str(e))
    return dataclasses.replace(base, merge=mf.route, follow_main=mf.seed, manifest=mf)


def attach(m: Machine, texts: Mapping[str, str | None]) -> Machine:
    return dataclasses.replace(m, repos=tuple(with_manifest(r, texts.get(r.name)) if r.name in texts else r for r in m.repos))


# ---- the cache and origin/main ----

def cache_dir(state: str) -> str:
    return os.path.join(state, "manifests")


def cache_file(state: str, repo: str) -> str:
    return os.path.join(cache_dir(state), f"{repo}.toml")


def read_cache(state: str, repo: str) -> str | None:
    """The cached text ("" = origin/main had none), or None when nothing was cached yet."""
    try:
        with open(cache_file(state, repo), encoding="utf-8") as f:
            return f.read()
    except (OSError, UnicodeDecodeError):
        return None


def write_cache(state: str, repo: str, text: str) -> None:
    os.makedirs(cache_dir(state), exist_ok=True)
    tmp = cache_file(state, repo) + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.replace(tmp, cache_file(state, repo))


def read_origin(m: Machine, p: Placement, repo: RepoFacts) -> str | None:
    """The manifest text at origin/<main> ("" = the file is not there), or None when the clone or the ref is unreadable.
    No checkout is needed and nothing is fetched: `git show origin/<main>:.stile/manifest.toml`."""
    clone = repo.clone(m, p)
    ref = f"refs/remotes/origin/{repo.main}"
    if not os.path.isdir(clone) or gitx.run_git(m, p, clone, "rev-parse", "--verify", "--quiet", ref + "^{commit}", check=False).code != 0:
        return None
    r = gitx.run_git(m, p, clone, "show", f"{ref}:{MANIFEST_PATH}", check=False)
    return r.out if r.code == 0 else ""


def refresh(m: Machine, p: Placement, repo: RepoFacts, state: str) -> RepoFacts:
    """Re-read the repo's manifest from origin/main, update the cache and return the repo with its facts. When origin/main
    cannot be read the cached copy stands."""
    text = read_origin(m, p, repo)
    if text is None:
        return with_manifest(repo, read_cache(state, repo.name))
    write_cache(state, repo.name, text)
    return with_manifest(repo, text)


def attach_cached(m: Machine, p: Placement, state: str) -> Machine:
    """What load() does: the cached manifest of each repo; a repo never cached is read once from origin/main."""
    out = []
    for r in m.repos:
        text = read_cache(state, r.name)
        if text is None and p in r.placements:
            try:
                out.append(refresh(m, p, r, state))
            except OSError:  # an unwritable state dir: the repo has no manifest facts, doctor says why
                out.append(with_manifest(r, None))
            continue
        out.append(with_manifest(r, text))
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
        what = r.manifest_error or (f"route {r.merge}" + (", seed" if r.follow_main else "") if r.manifest else "no manifest")
        lines.append(f"{r.name}: {what}")
    return {"repos": rows, "text": "\n".join(lines) + "\n"}


cli.register("manifest", _args, cmd_manifest)
