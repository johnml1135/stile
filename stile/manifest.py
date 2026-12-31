"""The repo manifest: `.stile/manifest.toml`, a repo's own rules (docs/adr/0007).

The manifest is optional: a repo without one has no declared tools. The land route is not in it: it is
who lands where on this machine, so `merge` stays in machine.toml. The manifest is read from origin/main with `git show`, so it needs a clone but no checkout, and a copy is cached under
the placement's state dir (`<state>/manifests/<repo>.toml`, keyed by the origin/main sha in `<repo>.key`; an empty file
means "origin/main has none"; a failure to read is never cached as "none"). `load()` reads
only the cache, so a hook or a shim never runs git for it. `refresh()` is the one place that reads origin/main;
`stile manifest refresh`, heal and install call it. A manifest that fails validation leaves its repo with no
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
from .machine import (Machine, Manifest, PLACEMENTS, Placement, RepoFacts, Rule, Tool, WriteRule, _ENV_KEY, _NOTE, _RULE_ID,
                      _Validator)

MANIFEST_PATH = ".stile/manifest.toml"
_MODE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_TOOL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")
_RULE_MATCH = frozenset({"argv", "argv_any", "flags_any", "flags_none", "regex"})  # what the command's text alone can tell


class _ManifestValidator(_Validator):
    def manifest(self, raw: dict, repo: RepoFacts, taken: frozenset[str]) -> Manifest:
        # `seed` and `build.incremental` are accepted and never read: stile builds nothing, and repositories still carry them
        t = self.table(raw, "", {"schema", "build", "seed", "tools", "worktree", "guard"}, ("schema",))
        if self.int_(t["schema"], "schema") != 1:
            self.fail("schema", "must be 1")
        modes = self.modes(t.get("build", {}))
        outputs, data = self.build_rules(t.get("build", {}))
        tools = self.tools(t.get("tools", []))
        keep, clean = self.worktree_rules(t.get("worktree", {}))
        rules, write_rules, dropped = self.guard(t.get("guard", {}), taken)
        return Manifest(modes=MappingProxyType(modes), tools=tools, build_outputs=outputs, build_data=data,
                        worktree_keep=keep, worktree_clean=clean, rules=rules, write_rules=write_rules,
                        dropped_rules=dropped)

    def guard(self, v, taken: frozenset[str]) -> tuple[tuple[Rule, ...], tuple[WriteRule, ...], tuple[str, ...]]:
        """[[guard.rules]] and [[guard.write_rules]]: refusals for the guard hook only. Data: nothing here is ever run.
        Also the ids of the rules left out because machine.toml has them."""
        t = self.table(v, "guard", {"rules", "write_rules"})
        seen, dropped = set(), []
        out = []
        for name, read in (("rules", self.command_rule), ("write_rules", self.write_rule)):
            raw, kept = t.get(name, []), []
            if not isinstance(raw, list):
                self.fail(f"guard.{name}", "must be an array of tables")
            for i, r in enumerate(raw):
                rule = read(r, f"guard.{name}[{i}]")
                if rule.id in seen:  # one namespace: events and messages name a rule by its id alone
                    self.fail(f"guard.{name}[{i}].id", f"duplicate rule id {rule.id}")
                seen.add(rule.id)
                dropped.append(rule.id) if rule.id in taken else kept.append(rule)
            out.append(tuple(kept))
        return out[0], out[1], tuple(dropped)

    def shared(self, t: dict, k: str) -> dict:
        """The keys both kinds of rule have."""
        line = lambda x, kk: self.str_(x, kk, _NOTE, "one line, at most 300 characters")
        return {
            "id": self.str_(t["id"], f"{k}.id", _RULE_ID, "G- followed by capitals, digits and '-'"),
            "use": line(t["use"], f"{k}.use"), "why": line(t["why"], f"{k}.why"),
            "placements": self.get(t, "placements", k, lambda x, kk: self.subset(x, kk, PLACEMENTS), PLACEMENTS),
            "blocks": self.get(t, "blocks", k, self.bool_, True),
            "allow_env": self.get(t, "allow_env", k, lambda x, kk: self.str_(x, kk, _ENV_KEY, "an environment variable name"), None)}

    def command_rule(self, r, k: str) -> Rule:
        from .guard.gen_filter import condition
        t = self.table(r, k, {"id", "match", "use", "why", "allow_env", "blocks", "placements", "value_options"},
                       ("id", "match", "use", "why"))
        self.table(t["match"], f"{k}.match", _RULE_MATCH)
        match = self.match(t["match"], f"{k}.match")
        if condition(match) is None:  # it would make every command on the machine start the guard
            self.fail(f"{k}.match", "the hook's pre-filter cannot narrow this: give argv or argv_any, "
                                    "or a regex with 3 literal characters in a row")
        options = ()
        if "value_options" in t:
            options = self.strlist(t["value_options"], f"{k}.value_options", nonempty=True)
            if not (match.argv or match.argv_any):
                self.fail(f"{k}.value_options", "needs argv or argv_any")
            if not all(o.startswith("-") for o in options):
                self.fail(f"{k}.value_options", "each must be an option, starting with '-'")
        return Rule(match=match, enforcers=("claude",), value_options=options, **self.shared(t, k))

    def write_rule(self, r, k: str) -> WriteRule:
        t = self.table(r, k, {"id", "max_lines", "use", "why", "paths", "allow_env", "blocks", "placements"},
                       ("id", "max_lines", "use", "why"))
        paths = ()
        if "paths" in t:
            paths = self.strlist(t["paths"], f"{k}.paths", nonempty=True)
            for i, g in enumerate(paths):
                if why := pathglob.problem(g):
                    self.fail(f"{k}.paths[{i}]", f"{g!r} {why}")
        return WriteRule(max_lines=self.int_(t["max_lines"], f"{k}.max_lines", 1), paths=paths, **self.shared(t, k))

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


def parse(text: str, repo: RepoFacts, *, taken: frozenset[str] | set[str] = frozenset()) -> Manifest:
    """The manifest for `repo` from its file text; MachineError names the repo's manifest and the bad key."""
    source = f"{repo.name} {MANIFEST_PATH}"
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise MachineError(source, "file", f"is not valid TOML: {e}") from e
    return _ManifestValidator(source).manifest(raw, repo, frozenset(taken))


def with_manifest(repo: RepoFacts, text: str | None, taken: frozenset[str] = frozenset()) -> RepoFacts:
    """`repo` carrying the facts its manifest text declares; blank or None text clears them. `taken`: machine.toml's
    rule ids; a manifest rule with one of them is left out. Whatever goes wrong with the text is this repo's
    manifest_error: a repo's file never stops the machine's own rules."""
    base = dataclasses.replace(repo, manifest=None, manifest_error="", manifest_unconfirmed=False,
                               worktree_rules_unknown=False)
    if not text or not text.strip():
        return base
    try:
        mf = parse(text, repo, taken=taken)
    except Exception as e:  # noqa: BLE001 - also OverflowError and RecursionError, from tomllib or re
        try:
            declared = "worktree" in tomllib.loads(text)
        except Exception:  # noqa: BLE001
            declared = True  # unreadable: it may hold keep rules
        why = str(e) if isinstance(e, MachineError) else f"{repo.name} {MANIFEST_PATH}: cannot be read: {type(e).__name__}: {e}"
        return dataclasses.replace(base, manifest_error=why, worktree_rules_unknown=declared)
    return dataclasses.replace(base, manifest=mf)


def rule_ids(m: Machine) -> frozenset[str]:
    return frozenset(r.id for r in m.guardrails.rules)


def attach(m: Machine, texts: Mapping[str, str | None]) -> Machine:
    taken = rule_ids(m)
    return dataclasses.replace(m, repos=tuple(with_manifest(r, texts.get(r.name), taken) if r.name in texts else r for r in m.repos))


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
    """True when the cached manifest (or its absence) was read from a real origin/main.
    The key alone is not enough: the cache file must exist and parse, or the repo's rules are unknown, not absent."""
    if not _SHA.match(read_key(state, repo) or ""):
        return False
    text = read_cache(state, repo)
    if text is None:
        return False
    try:
        tomllib.loads(text)
    except Exception:  # noqa: BLE001 - see with_manifest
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
    taken = rule_ids(m)
    keep = repo if cached is None else with_manifest(repo, cached, taken)  # nothing cached and nothing readable: the repo as it was given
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
        return with_manifest(repo, cached, taken), "ok"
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
    return with_manifest(repo, text, taken), "ok"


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
        out.append(dataclasses.replace(with_manifest(r, text, rule_ids(m)), manifest_unconfirmed=unconfirmed))
    return dataclasses.replace(m, repos=tuple(out))


# ---- stile manifest [show|refresh] [<repo>] ----

def _args(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("action", choices=("show", "refresh"),
                     help="show cached manifest or refresh from origin/main")
    sub.add_argument("repo", nargs="?",
                     help="configured repo name (default: all repos on this placement)")


def cmd_manifest(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    from .paths import paths_for
    state = paths_for(p, os.environ).state
    repos = [m.repo(args.repo)] if args.repo else [r for r in m.repos if p in r.placements]
    rows, lines = {}, []
    if args.action == "refresh":
        repos = [refresh(m, p, r, state) for r in repos]
        from .install import refresh_filter  # install imports this module
        refresh_filter(m, p, paths_for(p, os.environ))
    for r in repos:
        rows[r.name] = r.manifest.to_json() if r.manifest else None
        what = r.manifest_error or (f"{len(r.manifest.tools)} tools" if r.manifest else "no manifest")
        lines.append(f"{r.name}: {what}")
    return {"repos": rows, "text": "\n".join(lines) + "\n"}


cli.register("manifest", _args, cmd_manifest,
             help="Show or refresh a repo's .stile/manifest.toml from origin/main.")
