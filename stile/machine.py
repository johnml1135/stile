"""machine.toml: the types, load() and the pure validate() (spec 4.2 and 4.3)."""
from __future__ import annotations

import dataclasses
import hashlib
import math
import ntpath
import os
import posixpath
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal

from .errors import MachineError, UnknownRepo, Usage
from .placement import detect, other

Placement = Literal["windows", "wsl"]
Merge = Literal["pr", "windows", "wsl", "direct"]
PrStyle = Literal["batch", "single"]
PLACEMENTS: tuple[Placement, ...] = ("windows", "wsl")
PANE_MEMORY_MAX = 12 * 1024 ** 3
BACKGROUND_MEMORY_MAX = 8 * 1024 ** 3
ENFORCERS = ("shim", "claude", "codex")


def _jsonable(value):
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: _jsonable(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, Mapping):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_jsonable(v) for v in value]
    return value


class _Json:
    __slots__ = ()

    def to_json(self) -> dict:
        return _jsonable(self)


@dataclass(frozen=True, slots=True)
class DiskFact(_Json):
    name: str
    path: str
    warn_gb: float
    block_gb: float


CACHE_KINDS = ("sccache", "nuget", "cargo", "uv", "pip", "playwright")


_CACHE_BASENAMES = {"nuget": {"packages"}, "cargo": {"registry"}, "playwright": {"ms-playwright"}, "pip": {"pip"}, "uv": {"uv"}}


def _norm(p: Placement, path: str) -> str:
    path = path.replace("\\", "/").rstrip("/") if p == "windows" else posixpath.normpath(path)
    return (path.lower() if p == "windows" else path) or "/"


def cache_path_refusal(p: Placement, kind: str, path: str, protected: dict[str, tuple[str, bool]], sccache_dir: str | None = None) -> str | None:
    """Why a cache path must never be evicted from, or None. `protected` maps a label to (path, inside_too): no cache may equal or hold that path, and
    for repos_root and the worktree roots not sit inside it either (the home folder may hold a cache). The folder's own name must be the one the tool uses, so a path that is
    merely absolute (`~`, a repo parent) is refused here; heal checks the folder's contents too (cache_cap.layout_refusal)."""
    n = _norm(p, path)
    if n == "/" or re.fullmatch(r"[a-z]:", n, re.IGNORECASE):
        return f"{path} is a disk root"
    for label, (other, inside) in protected.items():
        o = _norm(p, other)
        if n == o or (inside and n.startswith(o.rstrip("/") + "/")) or o.startswith(n.rstrip("/") + "/"):
            return f"{path} is, holds or sits inside {label} ({other})"
    base = n.rsplit("/", 1)[-1]
    if kind == "sccache":
        if not (base == "sccache" or (sccache_dir and _norm(p, sccache_dir) == n)):
            return f"{path} is not the sccache directory (a folder named sccache, or build.sccache_dir)"
    elif base not in _CACHE_BASENAMES[kind]:
        return f"{path} is not a {kind} cache folder (its name must be {' or '.join(sorted(_CACHE_BASENAMES[kind]))})"
    return None


def protected_paths(facts: "PlacementFacts", repos, pl: Placement) -> dict[str, tuple[str, bool]]:
    """What no cache path may equal or hold (and, for the checkouts, sit inside): home, repos_root, every worktree root."""
    prot = {"repos_root": (facts.repos_root, True)}
    if facts.user and pl == "wsl":
        prot["the home folder"] = (f"/home/{facts.user}", False)
    for r in repos:
        if pl in r.worktrees:
            prot[f"{r.name} worktrees"] = (r.worktrees[pl], True)
    return prot


@dataclass(frozen=True, slots=True)
class CacheFact(_Json):
    name: str
    kind: str  # what a unit of it is (stile/cache_cap.py): one of CACHE_KINDS
    path: str
    cap: str  # "10G": K, M, G or T
    cap_bytes: int


@dataclass(frozen=True, slots=True)
class BuildFacts(_Json):
    nice: int | None
    ionice_class: int | None
    max_build_jobs: int
    env: Mapping[str, str]
    sccache_port: int = 4226  # SCCACHE_SERVER_PORT: each placement has its own, since mirrored networking shares loopback
    sccache_dir: str | None = None  # the cache directory this placement's server must report (doctor D-W12 / D-L12)
    caches: tuple[CacheFact, ...] = ()  # size-capped caches (`stile heal` evicts least-recently-used units over the cap)

    @property
    def sccache_cap(self) -> str | None:
        """The cap of the sccache cache, exported as SCCACHE_CACHE_SIZE; None leaves sccache's own default."""
        return next((c.cap for c in self.caches if c.kind == "sccache"), None)


@dataclass(frozen=True, slots=True)
class AdmitFacts(_Json):
    reserve_mem_gb: float
    load_per_core: float
    grant_interval_s: float = 15.0  # no admit passes this soon after another grant: its load has not shown yet


@dataclass(frozen=True, slots=True)
class ReclaimFacts(_Json):
    floor_mb: int
    min_excess_mb: int
    interval_s: int


@dataclass(frozen=True, slots=True)
class MetricsFacts(_Json):
    """`[placements.wsl.metrics]`: the metrics stack (stile/metrics.py), required (ADR 0012): on with these defaults when the
    table is absent. `enabled = false` opts out and needs a `reason`; doctor warns on an opt-out and fails when it has none."""
    enabled: bool = True
    reason: str | None = None
    vm_port: int = 18428
    node_port: int = 9100
    cadvisor_port: int = 18480
    process_port: int = 9256
    vmalert_port: int = 18880
    retention: str = "1y"
    memory_percent: int = 10  # VictoriaMetrics -memory.allowedPercent
    scrape_interval_s: int = 15
    process_interval_s: int = 30
    store_warn_gb: float = 20.0  # doctor D-L17 warns when the store is larger

    @property
    def ports(self) -> dict[str, int]:
        return {"victoria-metrics": self.vm_port, "node_exporter": self.node_port, "cadvisor": self.cadvisor_port,
                "process-exporter": self.process_port, "vmalert": self.vmalert_port}


@dataclass(frozen=True, slots=True)
class ScratchFacts(_Json):
    """Cleanup of ended Claude sessions' scratch folders (docs/scratch.md)."""
    list_after_hours: float = 24
    delete_after_hours: float = 48
    report_only: bool = False


@dataclass(frozen=True, slots=True)
class AgyPruneFacts(_Json):
    """Retention cleanup of ended Antigravity CLI brain/conversation folders (WSL only)."""
    root: str
    keep_days: float = 7.0
    report_only: bool = False


@dataclass(frozen=True, slots=True)
class PlacementFacts(_Json):
    name: Placement
    repos_root: str
    python: str
    git: str
    gh: str
    bridge_port: int
    disks: tuple[DiskFact, ...]
    build: BuildFacts
    admit: AdmitFacts
    defender_exclusions: tuple[str, ...] = ()  # windows only
    machine_source: str | None = None  # windows only: the tracked copy of this machine file, so doctor D-X2 can compare it
    shared_dirs: tuple[str, ...] = ()  # wsl only: top-level folders of repos_root that are never a lane, beside the built-in shared names (tmp, accum-bin, .orphans, _briefs)
    audit_script: str | None = None  # wsl only: a deployment audit script `stile heal` runs (`bash <script> [--fix]`, see README)
    distro: str | None = None  # wsl only from here
    user: str | None = None
    vhdx: str | None = None
    disk_gb: int | None = None
    work_vhdx: str | None = None  # the separate disk holding repos_root (all work_* keys are set together)
    work_gb: int | None = None
    work_fstype: str | None = None
    work_mount: str | None = None
    work_label: str | None = None
    networking: Literal["mirrored"] | None = None
    reclaim: ReclaimFacts | None = None
    scratch: ScratchFacts | None = None  # wsl only; absent = `stile heal` deletes no scratch folder
    agy_prune: AgyPruneFacts | None = None  # wsl only; absent = `stile heal` deletes no Antigravity CLI brain/conversation data
    metrics: MetricsFacts = MetricsFacts()  # wsl only; the stack is on unless the machine file opts out
    pane_memory_max: int | None = PANE_MEMORY_MAX  # wsl only: MemoryMax of every agent pane scope; None ("off") = no limit
    background_memory_max: int | None = BACKGROUND_MEMORY_MAX  # cap of a `stile run --class background` without --memory-max


def _join(p: Placement, *parts: str) -> str:
    return (ntpath if p == "windows" else posixpath).join(*parts)


def _within(path: str, base: str, p: Placement) -> bool:
    mod = ntpath if p == "windows" else posixpath
    norm = lambda s: mod.normcase(mod.normpath(s))
    path, base = norm(path), norm(base)
    return path == base or path.startswith(base.rstrip(mod.sep) + mod.sep)


@dataclass(frozen=True, slots=True)
class Tool(_Json):
    """A tool a repo's build or tests need on PATH, declared in the repo's manifest; `stile doctor` checks it generically."""
    name: str  # the executable's name, looked up on PATH
    why: str = ""
    fix: str = ""  # how to install it, shown as the doctor fix
    placements: tuple[Placement, ...] = ("windows", "wsl")


# What `stile scorecard` reads from a repo's build and test log: one JSON object a line, declared in the machine file
# ([scorecard.repos.<name>]).
SCORECARD_FIELDS = ("ts", "mode", "target", "worktree", "head", "tree", "filter", "wait_s", "build_s", "test_s", "total_s",
                    "exit", "compiled", "written_bytes")
SCORECARD_RULES = ("cpu_per_run_s", "disk_written_gb", "repo_written_gb", "free_lost_gb", "worktrees", "worktrees_idle",
                   "build_gb", "repeats", "whole_suite", "recompiles", "repeat_failures", "wait_h", "run_written_gb",
                   "other_written_gb")


@dataclass(frozen=True, slots=True)
class LogDecl(_Json):
    log: str  # may hold {git_common}, {cache} and {home}
    fields: Mapping[str, str]  # one of SCORECARD_FIELDS -> the key in the line (dots reach into nested objects)
    everything: str | None = None  # the target value that means the whole suite
    release_modes: tuple[str, ...] = ()  # modes that are never counted as a whole-suite run
    build_dirs: tuple[str, ...] = ()  # names of build folders inside a worktree


@dataclass(frozen=True, slots=True)
class ScorecardFacts(_Json):
    repos: Mapping[str, LogDecl] = MappingProxyType({})
    limits: Mapping[str, float] = MappingProxyType({})  # rule -> absolute limit, over the default in scorecard.py


@dataclass(frozen=True, slots=True)
class Manifest(_Json):
    """The repo's own rules, read from `.stile/manifest.toml` at origin/main (docs/adr/0007)."""
    modes: Mapping[str, tuple[str, ...]] = MappingProxyType({})  # named build modes: mode -> argv
    tools: tuple[Tool, ...] = ()
    build_outputs: tuple[str, ...] = ()  # [build] outputs: directory names that are build output (worktree removal may delete them)
    build_data: tuple[str, ...] = ()  # [build] data: file name patterns that are never build output, wherever they sit
    worktree_keep: tuple[str, ...] = ()  # [worktree] keep: globs of ignored or untracked paths whose removal is refused (docs/adr/0009)
    worktree_clean: tuple[str, ...] = ()  # [worktree] clean: globs of ignored or untracked paths a removal may delete (data names still block)
    rules: tuple[Rule, ...] = ()  # [[guard.rules]]: what the guard hook refuses when a command acts on this repo
    dropped_rules: tuple[str, ...] = ()  # ids of manifest rules left out: machine.toml has a rule of that id
    write_rules: tuple[WriteRule, ...] = ()  # [[guard.write_rules]]: which large files in this repo no write replaces


@dataclass(frozen=True, slots=True)
class RepoFacts(_Json):
    name: str
    merge: Merge
    placements: tuple[Placement, ...]
    origin: str
    main: str
    worktrees: Mapping[Placement, str]
    note: str = ""  # optional per-repo instruction shown in the profile
    manifest: Manifest | None = None
    manifest_error: str = ""  # why the cached manifest was refused; the repo then has no declared tools
    worktree_rules_unknown: bool = False  # the refused manifest names [worktree] rules (or is not readable TOML): keep rules are unknown
    manifest_unconfirmed: bool = False  # the cached manifest was not read from a real origin/main: its rules are unknown, not absent
    trim: tuple[str, ...] = ()  # worktree-relative globs of regenerable caches `stile worktree trim` may delete in an idle worktree (docs/worktree-trim.md)
    auto_remove: bool = True  # false: `stile worktree sweep` never removes this repo's worktrees (docs/worktrees.md)
    pr_style: PrStyle | None = None  # merge = "pr" only: "batch" (sole-maintainer train PRs) or "single" (upstream single-topic)

    def clone(self, m: Machine, p: Placement) -> str:
        return _join(p, m.placements[p].repos_root, self.name)

    def bridge_url(self, m: Machine, served_by: Placement) -> str:
        return f"git://127.0.0.1:{m.placements[served_by].bridge_port}/{self.name}"

    def other_remote(self, p: Placement) -> Placement:
        return other(p)

    def main_source(self, p: Placement) -> str:
        """Where local main comes from (spec 4.10.1): origin, or the merge placement's bridge remote."""
        return "origin" if self.merge in ("pr", "direct", p) else self.merge


@dataclass(frozen=True, slots=True)
class Match(_Json):
    """One rule's match. Every field that is set must hold (AND), with two exceptions: `argv` and `argv_any` are
    alternatives (any one prefix), and the filesystem predicates `repo_on_other_fs` and `dest_on_other_fs` are
    alternatives of each other. `dest_on_other_fs` is the first non-option argument after the `git worktree`
    subcommand (add, move, remove, repair, lock, unlock). `flags_none` negates: none of its options may be present.
    `target_is_worktree` holds when a path the command deletes (`rm`, `Remove-Item`) is exactly such a root; it needs argv or argv_any."""
    argv: tuple[str, ...] | None = None
    flags_any: tuple[str, ...] = ()
    cwd_under: str | None = None
    git_head_is_main: bool = False
    dest_on_other_fs: bool = False
    repo_on_other_fs: bool = False
    branch_is_other: bool = False
    target_is_worktree: bool = False  # a path argument is a worktree root, a repo clone, a worktrees folder or the repos root
    regex: str | None = None
    reads: tuple[str, ...] = ()
    argv_any: tuple[tuple[str, ...], ...] = ()  # several argv prefixes, any of which matches
    flags_none: tuple[str, ...] = ()  # the rule does not match when any of these options is present (--abort)


@dataclass(frozen=True, slots=True)
class Rule(_Json):
    id: str
    placements: tuple[Placement, ...]
    match: Match
    use: str
    why: str
    enforcers: tuple[Literal["shim", "claude", "codex"], ...]
    blocks: bool = True  # False: the rule only ever warns, even in block mode (it never stops work)
    allow_env: str | None = None  # a manifest rule only: off when the hook's own environment has this set to 1
    value_options: tuple[str, ...] = ()  # a manifest rule only: options whose next word is stepped over with them


@dataclass(frozen=True, slots=True)
class WriteRule(_Json):
    """A manifest's [[guard.write_rules]] entry: no whole-file write replaces a file with more than `max_lines` lines."""
    id: str
    placements: tuple[Placement, ...]
    max_lines: int
    use: str
    why: str
    paths: tuple[str, ...] = ()  # globs from the repo's root; none: every file
    blocks: bool = True
    allow_env: str | None = None


@dataclass(frozen=True, slots=True)
class GuardFacts(_Json):
    agent_env: tuple[str, ...]
    rules: tuple[Rule, ...]


STILE_KEEP = ".stile-keep"  # the marker stile always writes and honours at a worktree's root


@dataclass(frozen=True, slots=True)
class LaneFacts(_Json):
    """What stile knows of the tool that runs agent lanes on this machine: nothing, unless the machine file says."""
    env: str | None = None  # an environment variable a lane jail exports (its value names the lane); stile then confines itself
    keep_markers: tuple[str, ...] = ()  # more root files that keep a worktree from the lane tool's cleanup
    stale_days: float | None = None  # idle days after which a lane worktree is reported stale; None = never
    repo_stale_days: tuple[tuple[str, float], ...] = ()  # per-repo override of stale_days; 0 = this repo is never stale

    def stale_after(self, repo: str | None) -> float | None:
        """Idle days after which a worktree of `repo` is stale, or None when none is configured (or 0: exempt)."""
        days = dict(self.repo_stale_days).get(repo, self.stale_days) if repo is not None else self.stale_days
        return days or None

    @property
    def markers(self) -> tuple[str, ...]:
        """Every root marker that keeps a worktree: stile's own, then the configured ones."""
        return (STILE_KEEP, *(k for k in self.keep_markers if k != STILE_KEEP))


@dataclass(frozen=True, slots=True)
class AgentsFacts(_Json):
    """Where `stile agents` looks and how it judges (the optional `[agents]` table); every field has a default."""
    config_dirs: tuple[str, ...] = ("~/.claude",)  # Claude config roots; a leading ~ is the user's home
    pane_env: tuple[str, ...] = ("HERDR_PANE_ID",)  # environment variables that name the pane (terminal slot) a process runs in, first set wins
    notify: tuple[str, ...] = ()  # argv template for --notify, {target} (or {pane}) and {text} replaced; empty = digest file only
    idle_hours: float = 6.0  # a live session with no write for this long is idle-session
    working_minutes: float = 30.0  # a write or running tool within this long is working
    idle_subagent_hours: float = 1.0  # a subagent with no handback and a live parent is reported as idle-subagent (information only) after this long without a write
    window_hours: float = 72.0  # subagent transcripts untouched for longer than this are not read
    reap_after_minutes: float = 10.0  # a wait-loop orphan must be this old before --reap-orphans signals it
    stale_record_days: float = 7.0  # `stile heal` deletes a stale-record session file only when it and its session's transcript are older than this
    summarise: tuple[str, ...] = ()  # argv for `stile view`'s summaries: prompt on stdin, text on stdout; empty = none
    tabs: tuple[str, ...] = ()  # argv that prints the lane runner's tabs as JSON, for `stile lead` and `stile view`


ROLE_KEYS = ("implementer", "reviewer", "fixer")
# never a flag that skips permission checks, and nothing that turns off the hook the queue's guardrails run in
_UNSAFE_AGENT_ARG = re.compile(r"dangerously|bypass|^--yolo$|^--(bare|safe-mode|settings)($|=)", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class PoolAgents(_Json):
    """`[queue.agents.<pool>]`: the argv that runs each role in that pool (the brief on stdin), and its environment."""
    pool: str
    implementer: tuple[str, ...]
    reviewer: tuple[str, ...]
    fixer: tuple[str, ...]
    env: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class QueueFacts(_Json):
    """`stile queue` (the optional `[queue]` table, docs/queue.md). Off: no repo is enabled by default."""
    repos: tuple[str, ...] = ()  # the repos whose issues may be queued; each needs merge = "pr"
    ask_before_merge: tuple[str, ...] = ()  # repos whose every merge waits for `stile queue approve`
    per_repo: int = 3  # issues in progress, and agents, per repo; at most 3
    max_agents: int = 3  # agents on the machine
    implement_hours: float = 4.0  # time limit per stage; docs/queue.md
    review_hours: float = 1.0
    fix_hours: float = 2.0
    merge_hours: float = 6.0
    merge_method: str = "squash"  # without a GitHub merge queue: merge, squash or rebase
    pools: tuple[str, ...] = ()  # argv that prints the pools' headroom as JSON; empty: each pool below, headroom unknown
    agents: tuple[PoolAgents, ...] = ()


@dataclass(frozen=True, slots=True)
class Machine(_Json):
    schema: int
    machine: str
    placements: Mapping[Placement, PlacementFacts]
    repos: tuple[RepoFacts, ...]
    guardrails: GuardFacts
    source: str
    digest: str  # sha256 of the file bytes
    adopt_keep: tuple[str, ...] = ()  # worktree folders stile never removes
    lanes: LaneFacts = LaneFacts()
    agents: AgentsFacts = AgentsFacts()
    queue: QueueFacts = QueueFacts()
    scorecard: ScorecardFacts = ScorecardFacts()

    def repo(self, name: str) -> RepoFacts:
        for r in self.repos:
            if r.name == name:
                return r
        raise UnknownRepo(f"no repo named {name!r} in {self.source}")

    def repo_at(self, path: str, p: Placement) -> RepoFacts | None:
        for r in self.repos:
            if p not in r.placements:
                continue
            if _within(path, r.clone(self, p), p) or _within(path, r.worktrees[p], p):
                return r
        return None


def digest_of(data: bytes) -> str:
    """sha256 of machine.toml with CRLF folded to LF, so a Windows checkout's copy matches the LF copies."""
    return hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()


def load(path: str | None = None, state: str | None = None) -> Machine:
    """Read machine.toml, then each repo's cached manifest from `state` (default: this placement's state dir when
    `path` is also the default). With an explicit `path` and no `state` no manifest is read."""
    if path is None:
        from .paths import paths_for
        paths = paths_for(detect(), os.environ)
        path = paths.machine_file
        state = state or paths.state
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError as e:
        raise MachineError(path, "file", f"cannot be read: {e.strerror or e}") from e
    try:
        raw = tomllib.loads(data.decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        raise MachineError(path, "file", f"is not valid TOML: {e}") from e
    m = validate(raw, source=path, digest=digest_of(data))
    if state:
        from . import manifest
        m = manifest.attach_cached(m, detect(), state)
    return m


# ---------------------------------------------------------------- validation

_NAME = re.compile(r"^[A-Za-z0-9._-]+$")
_FOLDER = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]*$")
_ENV_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_RULE_ID = re.compile(r"^G-[A-Z0-9-]+$")
_POSIX_USER = re.compile(r"^[a-z_][a-z0-9_-]*$")
_WIN_ABS = re.compile(r"^[A-Za-z]:[\\/]")
_WIN_ROOT = re.compile(r"^[A-Za-z]:[\\/]?$")
_NOTE = re.compile(r"^[^\x00-\x1f]{1,300}$")
_BRANCH = re.compile(r"^[A-Za-z0-9._/-]+$")
_MARKER = re.compile(r"^[A-Za-z0-9_.][A-Za-z0-9_.-]*$")
_REFUSED_ENV = ("PATH", "HOME", "CLAUDE_CONFIG_DIR", "CODEX_HOME", "SCCACHE_SERVER_PORT", "SCCACHE_CACHE_SIZE")  # build.sccache_port and build.sccache_cache_size
_REFUSED_ENV_PREFIX = ("STILE_",)
_CACHE_SIZE = re.compile(r"^[1-9][0-9]*[KMGT]$")
_REQUIRED = object()

_W_KEYS = {"repos_root", "python", "git", "gh", "bridge_port",
           "defender_exclusions", "machine_source", "disks", "build", "admit", "background_memory_max"}
_L_KEYS = {"distro", "user", "repos_root", "python", "git", "gh", "bridge_port",
           "vhdx", "disk_gb", "work_vhdx", "work_gb", "work_fstype", "work_mount", "work_label", "networking", "audit_script", "shared_dirs", "disks", "build", "admit", "reclaim", "scratch", "agy_prune", "metrics", "pane_memory_max",
           "background_memory_max"}
_MATCH_KEYS = {"argv", "argv_any", "flags_any", "cwd_under", "git_head_is_main", "dest_on_other_fs",
               "repo_on_other_fs", "branch_is_other", "target_is_worktree", "regex", "reads", "flags_none"}
_FS_PREDICATES = ("dest_on_other_fs", "repo_on_other_fs")
_GIT_STATE_PREDICATES = ("git_head_is_main", "branch_is_other")


def validate(raw: dict, *, source: str, digest: str = "", manifests: Mapping[str, str] | None = None) -> Machine:
    """Pure: turns a parsed machine.toml into a Machine or raises MachineError. It reads nothing from the
    environment, so a file loads the same on Windows and on WSL. `manifests` maps a repo name to the text of its
    `.stile/manifest.toml`; a repo without one has no land route."""
    m = _Validator(source).machine(raw, digest)
    if manifests:
        from . import manifest
        m = manifest.attach(m, manifests)
    return m




class _Validator:
    def __init__(self, source: str) -> None:
        self.source = source

    def fail(self, key: str, message: str):
        raise MachineError(self.source, key, message)

    # -- primitives
    def table(self, v, key: str, allowed: set[str], required: tuple[str, ...] = ()) -> dict:
        if not isinstance(v, dict):
            self.fail(key, "must be a table")
        for k in v:
            if k not in allowed:
                self.fail(f"{key}.{k}" if key else k, "unknown key")
        for k in required:
            if k not in v:
                self.fail(f"{key}.{k}" if key else k, "is required")
        return v

    def get(self, t: dict, name: str, path: str, check, default=_REQUIRED):
        key = f"{path}.{name}"
        if name not in t:
            if default is _REQUIRED:
                self.fail(key, "is required")
            return default
        return check(t[name], key)

    def str_(self, v, key: str, pattern: re.Pattern | None = None, what: str = "") -> str:
        if not isinstance(v, str) or not v:
            self.fail(key, "must be a non-empty string")
        if pattern is not None and not pattern.match(v):
            self.fail(key, f"must be {what or pattern.pattern}")
        return v

    def int_(self, v, key: str, lo: int | None = None, hi: int | None = None) -> int:
        if isinstance(v, bool) or not isinstance(v, int):
            self.fail(key, "must be an integer")
        if (lo is not None and v < lo) or (hi is not None and v > hi):
            self.fail(key, f"must be {self._range(lo, hi)}")
        return v

    def num(self, v, key: str, lo: float | None = None, lo_open: bool = False) -> float:
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            self.fail(key, "must be a number")
        if not math.isfinite(v):
            self.fail(key, "must be a finite number")
        if lo is not None and (v <= lo if lo_open else v < lo):
            self.fail(key, f"must be {'greater than' if lo_open else 'at least'} {lo}")
        return float(v)

    def bool_(self, v, key: str) -> bool:
        if not isinstance(v, bool):
            self.fail(key, "must be true or false")
        return v

    def strlist(self, v, key: str, item=None, nonempty: bool = False) -> tuple[str, ...]:
        if not isinstance(v, list):
            self.fail(key, "must be a list of strings")
        if nonempty and not v:
            self.fail(key, "must not be empty")
        return tuple((item or self.str_)(x, f"{key}[{i}]") for i, x in enumerate(v))

    @staticmethod
    def _range(lo, hi) -> str:
        if lo is not None and hi is not None:
            return f"between {lo} and {hi}"
        return f"at least {lo}" if lo is not None else f"at most {hi}"

    # -- path spellings
    def win_abs(self, v, key: str) -> str:
        self.str_(v, key)
        if not _WIN_ABS.match(v):
            self.fail(key, "must be an absolute Windows path (drive letter)")
        return v

    def posix_abs(self, v, key: str, user: str | None = None) -> str:
        self.str_(v, key)
        if user is not None and (v == "~" or v.startswith("~/")):
            v = f"/home/{user}" + v[1:]
        if not v.startswith("/"):
            self.fail(key, "must be an absolute path")
        return v

    def any_abs(self, v, key: str) -> str:
        self.str_(v, key)
        if not (_WIN_ABS.match(v) or v.startswith("/")):
            self.fail(key, "must be an absolute path (drive letter or /)")
        return v

    # -- top level
    def machine(self, raw: dict, digest: str) -> Machine:
        t = self.table(raw, "", {"schema", "machine", "placements", "repos", "guardrails", "adopt_keep", "lanes", "agents", "queue", "scorecard"},
                       ("schema", "machine", "placements"))
        if self.int_(t["schema"], "schema") != 1:
            self.fail("schema", "must be 1")
        name = self.str_(t["machine"], "machine", _NAME, "letters, digits, '.', '_' or '-'")
        pt = self.table(t["placements"], "placements", set(PLACEMENTS), ("windows",))
        placements = {"windows": self.windows(pt["windows"])}
        if "wsl" in pt:
            placements["wsl"] = self.wsl(pt["wsl"])
            if placements["windows"].bridge_port == placements["wsl"].bridge_port:  # V1
                self.fail("placements.wsl.bridge_port", "V1: must differ from the windows bridge_port")
            if placements["windows"].build.sccache_port == placements["wsl"].build.sccache_port:  # V1b: shared loopback
                self.fail("placements.wsl.build.sccache_port",
                          "must differ from the windows sccache_port: mirrored networking shares loopback, so one placement's sccache server would serve the other")
        repos = self.repos(t.get("repos", []), placements)
        guard = self.guardrails(t.get("guardrails", {}))
        keep = self.strlist(t.get("adopt_keep", []), "adopt_keep", self.any_abs)
        lanes = self.lanes(t.get("lanes", {}), {r.name for r in repos})
        agents = self.agents(t.get("agents", {}))
        queue = self.queue(t.get("queue", {}), {r.name: r for r in repos})
        card = self.scorecard(t.get("scorecard", {}), {r.name for r in repos})
        for pl, facts in placements.items():
            prot = protected_paths(facts, repos, pl)
            for c in facts.build.caches:
                if (why := cache_path_refusal(pl, c.kind, c.path, prot, facts.build.sccache_dir)):
                    self.fail(f"placements.{pl}.build.caches.{c.name}.path", why)
        return Machine(schema=1, machine=name, placements=MappingProxyType(placements), repos=repos,
                       guardrails=guard, source=self.source, digest=digest, adopt_keep=keep, lanes=lanes, agents=agents, queue=queue, scorecard=card)

    def scorecard(self, v, repo_names: set[str]) -> ScorecardFacts:
        t = self.table(v, "scorecard", {"repos", "limits"})
        repos = self.table(t.get("repos", {}), "scorecard.repos", repo_names)
        limits = self.table(t.get("limits", {}), "scorecard.limits", set(SCORECARD_RULES))
        return ScorecardFacts(
            MappingProxyType({n: self.log_decl(x, f"scorecard.repos.{n}") for n, x in repos.items()}),
            MappingProxyType({k: self.num(x, f"scorecard.limits.{k}", 0) for k, x in limits.items()}))

    def log_decl(self, v, k: str) -> LogDecl:
        t = self.table(v, k, {"log", "fields", "everything", "release_modes", "build_dirs"}, ("log", "fields"))
        raw = self.table(t["fields"], f"{k}.fields", set(SCORECARD_FIELDS), ("ts",))
        fields = {n: self.str_(x, f"{k}.fields.{n}") for n, x in raw.items()}
        return LogDecl(self.str_(t["log"], f"{k}.log"), MappingProxyType(fields),
                       self.get(t, "everything", k, self.str_, None),
                       self.get(t, "release_modes", k, self.strlist, ()),
                       self.get(t, "build_dirs", k, self.strlist, ()))

    def queue(self, v, repos: Mapping[str, RepoFacts]) -> QueueFacts:
        d = QueueFacts()
        t = self.table(v, "queue", {f.name for f in dataclasses.fields(d)})

        def pr_repos(x, key):
            names = self.strlist(x, key)
            for n in names:
                if n not in repos or repos[n].merge != "pr":
                    self.fail(key, f'{n!r} is not a declared repo with merge = "pr"')
            return names

        def hours(x, key):
            return self.num(x, key, 0, lo_open=True)

        def argv(x, key):
            words = self.strlist(x, key, lambda y, k: y if isinstance(y, str) else self.str_(y, k), True)
            self.str_(words[0], f"{key}[0]")
            if bad := next((w for w in words if _UNSAFE_AGENT_ARG.search(w)), None):
                self.fail(key, f"{bad!r} skips permission checks or the queue's guardrails; queue agents never get it")
            return words

        def agents(x, key):
            if not isinstance(x, dict):
                self.fail(key, "must be a table of pools")
            out = []
            for pool in sorted(x):
                where = f"{key}.{pool}"
                t2 = self.table(x[pool], where, {*ROLE_KEYS, "env"}, ROLE_KEYS)
                env = t2.get("env", {})
                if not (isinstance(env, dict) and all(isinstance(v, str) and _ENV_KEY.match(k) for k, v in env.items())):
                    self.fail(f"{where}.env", "must be a table of environment variable names and strings")
                out.append(PoolAgents(pool, *(argv(t2[r], f"{where}.{r}") for r in ROLE_KEYS), tuple(sorted(env.items()))))
            return tuple(out)

        def method(x, key):
            if x not in ("merge", "squash", "rebase"):
                self.fail(key, "must be merge, squash or rebase")
            return x

        checks = {"repos": pr_repos, "ask_before_merge": pr_repos,
                  "per_repo": lambda x, key: self.int_(x, key, 1, 3),
                  "max_agents": lambda x, key: self.int_(x, key, 1),
                  "merge_method": method, "pools": argv, "agents": agents}
        return QueueFacts(**{key: self.get(t, key, "queue", checks.get(key, hours), default)
                             for key, default in ((f.name, f.default) for f in dataclasses.fields(QueueFacts))})

    def agents(self, v) -> AgentsFacts:
        for key in ("owners", "default_target"):
            if isinstance(v, dict) and key in v:
                self.fail(f"agents.{key}", "was replaced by registered leads: delete the key, then run `stile lead register "
                                           "<repo>[#issue]`, `--path <prefix>` or `--default` (with `--tab <id or name>` "
                                           'for another tab). `notify` now gets the lead\'s pane as the tabs command lists '
                                           'it, so write any prefix in the argument, for example "wsl:{pane}"')
        t = self.table(v, "agents", {"config_dirs", "pane_env", "notify", "idle_hours", "working_minutes",
                                     "idle_subagent_hours", "window_hours", "reap_after_minutes", "stale_record_days",
                                     "summarise", "tabs"})
        d = AgentsFacts()

        def home_or_abs(x, key):
            self.str_(x, key)
            if not (x == "~" or x.startswith("~/") or x.startswith("/")):
                self.fail(key, "must be an absolute path or start with ~/")
            return x

        def notify(x, key):
            argv = self.strlist(x, key, nonempty=True)
            if not any("{text}" in a for a in argv):
                self.fail(key, "must contain {text}, which is replaced by the message")
            return argv

        def positive(x, key):
            return self.num(x, key, 0, lo_open=True)

        def command(x, key):
            argv = self.strlist(x, key, lambda y, k: y if isinstance(y, str) else self.str_(y, k), True)
            self.str_(argv[0], f"{key}[0]")  # an argument may be empty (`--tools ""`), the program may not
            return argv

        return AgentsFacts(
            config_dirs=self.get(t, "config_dirs", "agents", lambda x, key: self.strlist(x, key, home_or_abs, True), d.config_dirs),
            pane_env=self.get(t, "pane_env", "agents", lambda x, key: self.strlist(
                x, key, lambda y, k: self.str_(y, k, _ENV_KEY, "an environment variable name")), d.pane_env),
            notify=self.get(t, "notify", "agents", notify, d.notify),
            idle_hours=self.get(t, "idle_hours", "agents", positive, d.idle_hours),
            working_minutes=self.get(t, "working_minutes", "agents", positive, d.working_minutes),
            idle_subagent_hours=self.get(t, "idle_subagent_hours", "agents", positive, d.idle_subagent_hours),
            window_hours=self.get(t, "window_hours", "agents", positive, d.window_hours),
            reap_after_minutes=self.get(t, "reap_after_minutes", "agents", positive, d.reap_after_minutes),
            stale_record_days=self.get(t, "stale_record_days", "agents", positive, d.stale_record_days),
            summarise=self.get(t, "summarise", "agents", command, d.summarise),
            tabs=self.get(t, "tabs", "agents", command, d.tabs))

    def lanes(self, v, repo_names: set[str] = frozenset()) -> LaneFacts:
        t = self.table(v, "lanes", {"env", "keep_markers", "stale_days", "repo_stale_days"})

        def marker(x, key):
            self.str_(x, key, _MARKER, "a file name without a folder")
            if x == ".git":
                self.fail(key, "must not be .git")
            return x

        def per_repo(x, key):
            tbl = self.table(x, key, set(repo_names))  # an unknown key is a repo the machine file does not declare
            return tuple((r, self.num(tbl[r], f"{key}.{r}", 0)) for r in sorted(tbl))
        return LaneFacts(
            env=self.get(t, "env", "lanes", lambda x, key: self.str_(x, key, _ENV_KEY, "an environment variable name"), None),
            keep_markers=self.get(t, "keep_markers", "lanes", lambda x, key: self.strlist(x, key, marker), ()),
            stale_days=self.get(t, "stale_days", "lanes", lambda x, key: self.num(x, key, 0, lo_open=True), None),
            repo_stale_days=self.get(t, "repo_stale_days", "lanes", per_repo, ()))

    # -- placements
    def port(self, v, key: str) -> int:
        n = self.int_(v, key)
        if n != 9418 and not 1024 <= n <= 65535:
            self.fail(key, "must be 1024-65535, or 9418")
        return n

    def disks(self, v, key: str, p: Placement, user: str | None) -> tuple[DiskFact, ...]:
        if not isinstance(v, dict):
            self.fail(key, "must be a table of {name = {path, warn_gb, block_gb}}")
        out = []
        for name, d in v.items():
            k = f"{key}.{name}"
            self.str_(name, k, _NAME)
            d = self.table(d, k, {"path", "warn_gb", "block_gb"}, ("path", "warn_gb", "block_gb"))
            if p == "windows":
                path = self.str_(d["path"], f"{k}.path", _WIN_ROOT, "a drive root such as 'D:\\'")
            else:
                path = self.posix_abs(d["path"], f"{k}.path", user)
            warn, block = self.num(d["warn_gb"], f"{k}.warn_gb", 0), self.num(d["block_gb"], f"{k}.block_gb", 0)
            if block >= warn:
                self.fail(f"{k}.block_gb", "must be below warn_gb")
            out.append(DiskFact(name, path, warn, block))
        return tuple(out)

    def caches(self, v, key: str, p: Placement, user: str | None, sccache_dir: str | None) -> tuple[CacheFact, ...]:
        if not isinstance(v, dict):
            self.fail(key, "must be a table of {name = {path, cap}}")
        out, kinds = [], set()
        for name, d in v.items():
            k = f"{key}.{name}"
            self.str_(name, k, _NAME)
            d = self.table(d, k, {"path", "cap", "kind"}, ("cap",))
            kind = self.get(d, "kind", k, lambda x, kk: self.str_(x, kk), name)
            if kind not in CACHE_KINDS:
                self.fail(f"{k}.kind" if "kind" in d else k, f"is not a cache kind stile knows ({', '.join(CACHE_KINDS)}); name it one of them or give `kind`")
            if kind in kinds:
                self.fail(k, f"a second {kind} cache: one cap per kind")
            kinds.add(kind)
            if "path" in d:
                path = self.win_abs(d["path"], f"{k}.path") if p == "windows" else self.posix_abs(d["path"], f"{k}.path", user)
            elif kind == "sccache" and sccache_dir:
                path = sccache_dir
            else:
                self.fail(f"{k}.path", "is required" + (" (or set build.sccache_dir)" if kind == "sccache" else ""))
            if kind == "sccache" and sccache_dir and path != sccache_dir:
                self.fail(f"{k}.path", f"must equal build.sccache_dir ({sccache_dir}): one directory per server")
            cap = self.str_(d["cap"], f"{k}.cap", _CACHE_SIZE, "a size such as '10G' (K, M, G or T)")
            out.append(CacheFact(name, kind, path, cap, int(cap[:-1]) * {"K": 1024, "M": 1024 ** 2, "G": 1024 ** 3, "T": 1024 ** 4}[cap[-1]]))
        return tuple(out)

    def build_env(self, v, key: str) -> Mapping[str, str]:
        if not isinstance(v, dict):
            self.fail(key, "must be a table of strings")
        for k, val in v.items():
            if not _ENV_KEY.match(k):
                self.fail(f"{key}.{k}", "is not a valid environment variable name")
            if k.upper() in _REFUSED_ENV or k.upper().startswith(_REFUSED_ENV_PREFIX):
                self.fail(f"{key}.{k}", "is refused: stile and the agents own this variable")
            if not isinstance(val, str):
                self.fail(f"{key}.{k}", "must be a string")
        return MappingProxyType(dict(v))

    def common(self, t: dict, p: Placement, k: str, user: str | None):
        build_t = self.table(t.get("build", {}), f"{k}.build", {"nice", "ionice_class", "max_build_jobs", "env", "sccache_port", "sccache_dir", "caches"})
        for only_l in ("nice", "ionice_class"):
            if p == "windows" and only_l in build_t:
                self.fail(f"{k}.build.{only_l}", "applies to the wsl placement only")
        bk = f"{k}.build"
        sccache_dir = self.get(build_t, "sccache_dir", bk, lambda v, key: self.str_(v, key, re.compile(r"\S.*"), "a directory path"), None)
        caches = self.caches(build_t.get("caches", {}), f"{bk}.caches", p, user, sccache_dir)
        if sccache_dir is None:  # the cache's own path is the directory the server must report
            sccache_dir = next((c.path for c in caches if c.kind == "sccache"), None)
        build = BuildFacts(
            nice=self.get(build_t, "nice", bk, lambda v, key: self.int_(v, key, 0, 19), 10 if p == "wsl" else None),
            ionice_class=self.get(build_t, "ionice_class", bk, lambda v, key: self.int_(v, key, 1, 3),
                                  3 if p == "wsl" else None),
            max_build_jobs=self.get(build_t, "max_build_jobs", bk, lambda v, key: self.int_(v, key, 1),
                                    8 if p == "windows" else 12),
            env=self.get(build_t, "env", bk, self.build_env, MappingProxyType({})),
            sccache_port=self.get(build_t, "sccache_port", bk, lambda v, key: self.int_(v, key, 1024, 65535),
                                  4326 if p == "windows" else 4226),
            sccache_dir=sccache_dir, caches=caches)
        at = self.table(t.get("admit", {}), f"{k}.admit", {"reserve_mem_gb", "load_per_core", "grant_interval_s"})
        ak = f"{k}.admit"
        admit = AdmitFacts(
            reserve_mem_gb=self.get(at, "reserve_mem_gb", ak, lambda v, key: self.num(v, key, 0), 6.0),
            load_per_core=self.get(at, "load_per_core", ak, lambda v, key: self.num(v, key, 0, lo_open=True), 2.5),
            grant_interval_s=self.get(at, "grant_interval_s", ak, lambda v, key: self.num(v, key, 0), 15.0))
        return build, admit

    def metrics(self, v, k: str, reserved: dict[int, str]) -> MetricsFacts:
        mk = f"{k}.metrics"
        t = self.table(v, mk, {"enabled", "reason", "vm_port", "node_port", "cadvisor_port", "process_port", "vmalert_port",
                               "retention", "memory_percent", "scrape_interval_s", "process_interval_s", "store_warn_gb"})
        d = MetricsFacts()
        port = lambda v, key: self.int_(v, key, 1024, 65535)  # noqa: E731
        got = {name: self.get(t, name, mk, port, dataclasses.asdict(d)[name])
               for name in ("vm_port", "node_port", "cadvisor_port", "process_port", "vmalert_port")}
        if len(set(got.values())) != len(got):
            self.fail(mk, "the five ports must differ")
        for name, n in got.items():
            if n in reserved:
                self.fail(f"{mk}.{name}", f"{n} is the {reserved[n]}")
        enabled = self.get(t, "enabled", mk, self.bool_, True)
        reason = self.get(t, "reason", mk, lambda v, key: self.str_(v, key), None)
        if enabled and reason is not None:
            self.fail(f"{mk}.reason", "is only for `enabled = false`")
        return MetricsFacts(
            enabled=enabled, reason=reason,
            **got,
            retention=self.get(t, "retention", mk, lambda v, key: self.str_(v, key, re.compile(r"^[1-9][0-9]*[hdwy]?$"), "a number with an optional unit h, d, w or y (VictoriaMetrics -retentionPeriod)"), d.retention),
            memory_percent=self.get(t, "memory_percent", mk, lambda v, key: self.int_(v, key, 1, 60), d.memory_percent),
            scrape_interval_s=self.get(t, "scrape_interval_s", mk, lambda v, key: self.int_(v, key, 5, 300), d.scrape_interval_s),
            process_interval_s=self.get(t, "process_interval_s", mk, lambda v, key: self.int_(v, key, 5, 600), d.process_interval_s),
            store_warn_gb=self.get(t, "store_warn_gb", mk, lambda v, key: self.num(v, key, 0, lo_open=True), d.store_warn_gb))

    def windows(self, t) -> PlacementFacts:
        k = "placements.windows"
        t = self.table(t, k, _W_KEYS, ("repos_root", "python"))

        build, admit = self.common(t, "windows", k, None)
        return PlacementFacts(
            name="windows",
            repos_root=self.win_abs(t["repos_root"], f"{k}.repos_root"),
            python=self.win_abs(t["python"], f"{k}.python"),
            git=self.get(t, "git", k, self.win_abs, "C:\\Program Files\\Git\\cmd\\git.exe"),
            gh=self.get(t, "gh", k, self.win_abs, "C:\\Program Files\\GitHub CLI\\gh.exe"),
            bridge_port=self.get(t, "bridge_port", k, self.port, 9418),
            disks=self.disks(t.get("disks", {}), f"{k}.disks", "windows", None),
            build=build, admit=admit,
            background_memory_max=self.get(t, "background_memory_max", k, self.background_memory, BACKGROUND_MEMORY_MAX),
            machine_source=self.get(t, "machine_source", k, self.win_abs, None),
            defender_exclusions=self.get(t, "defender_exclusions", k,
                                         lambda v, key: self.strlist(v, key, self.win_abs), ()))

    def wsl(self, t) -> PlacementFacts:
        k = "placements.wsl"
        t = self.table(t, k, _L_KEYS, ("distro", "user", "repos_root", "vhdx", "disk_gb"))
        distro = self.str_(t["distro"], f"{k}.distro", _NAME, "letters, digits, '.', '_' or '-'")
        user = self.str_(t["user"], f"{k}.user", _POSIX_USER, "a POSIX user name")
        home = f"/home/{user}"
        repos_root = self.posix_abs(t["repos_root"], f"{k}.repos_root", user)
        if repos_root == "/mnt" or repos_root.startswith("/mnt/"):
            self.fail(f"{k}.repos_root", "must not be under /mnt/ (drvfs)")
        if not repos_root.startswith(home + "/"):
            self.fail(f"{k}.repos_root", f"must be under {home}/")

        def python(v, key):
            v = self.posix_abs(v, key, user)
            if v.startswith(home + "/.local/"):
                self.fail(key, "must not be under ~/.local: non-login and systemd callers lack it")
            return v

        def git(v, key):
            v = self.posix_abs(v, key, user)
            if v == "/usr/local/bin/git":
                self.fail(key, "must not be /usr/local/bin/git: that is the stile shim")
            return v

        posix = lambda v, key: self.posix_abs(v, key, user)

        def folder(v, key):
            return self.str_(v, key, _FOLDER, "a folder name, not a path")
        build, admit = self.common(t, "wsl", k, user)
        rt = self.table(t.get("reclaim", {}), f"{k}.reclaim", {"floor_mb", "min_excess_mb", "interval_s"})
        rk = f"{k}.reclaim"
        reclaim = ReclaimFacts(
            floor_mb=self.get(rt, "floor_mb", rk, lambda v, key: self.int_(v, key, 1024), 6144),
            min_excess_mb=self.get(rt, "min_excess_mb", rk, lambda v, key: self.int_(v, key, 0), 256),
            interval_s=self.get(rt, "interval_s", rk, lambda v, key: self.int_(v, key, 15, 3600), 60))
        if "disks" in t:
            disks = self.disks(t["disks"], f"{k}.disks", "wsl", user)
        else:
            disks = (DiskFact("root", "/", 75.0, 25.0),)

        def networking(v, key):
            if v != "mirrored":
                self.fail(key, "must be \"mirrored\"")
            return v

        work_vhdx = work_gb = work_fstype = work_mount = work_label = None
        if "work_vhdx" in t:
            work_vhdx = self.win_abs(t["work_vhdx"], f"{k}.work_vhdx")
            work_gb = self.get(t, "work_gb", k, lambda v, key: self.int_(v, key, 64, 16384))
            work_fstype = self.get(t, "work_fstype", k, lambda v, key: self.str_(v, key, _NAME, "a file system name"),
                                   "btrfs")
            work_mount = self.get(t, "work_mount", k, lambda v, key: self.posix_abs(v, key, user), repos_root)
            work_label = self.get(t, "work_label", k, lambda v, key: self.str_(v, key, _NAME, "a file system label"),
                                  "work")
            if work_mount == "/mnt" or work_mount.startswith("/mnt/"):
                self.fail(f"{k}.work_mount", "must not be under /mnt/ (drvfs)")
            if not (repos_root == work_mount or repos_root.startswith(work_mount.rstrip("/") + "/")):
                self.fail(f"{k}.work_mount", "must be repos_root or a folder above it")
        else:
            for extra in ("work_gb", "work_fstype", "work_mount", "work_label"):
                if extra in t:
                    self.fail(f"{k}.{extra}", "needs work_vhdx")

        return PlacementFacts(
            name="wsl", repos_root=repos_root,
            python=self.get(t, "python", k, python, "/usr/bin/python3"),
            git=self.get(t, "git", k, git, "/usr/bin/git"),
            gh=self.get(t, "gh", k, posix, "/usr/bin/gh"),
            bridge_port=self.get(t, "bridge_port", k, self.port, 9419),
            disks=disks, build=build, admit=admit, distro=distro, user=user,
            vhdx=self.win_abs(t["vhdx"], f"{k}.vhdx"),
            disk_gb=self.int_(t["disk_gb"], f"{k}.disk_gb", 64, 4096),
            work_vhdx=work_vhdx, work_gb=work_gb, work_fstype=work_fstype, work_mount=work_mount,
            work_label=work_label,
            scratch=self.get(t, "scratch", k, self.scratch, None),
            agy_prune=self.get(t, "agy_prune", k, lambda v, key: self.agy_prune(v, key, user), None),
            networking=self.get(t, "networking", k, networking, "mirrored"), reclaim=reclaim,
            metrics=(self.metrics(t["metrics"], k, {self.get(t, "bridge_port", k, self.port, 9419): "bridge_port",
                                                    build.sccache_port: "build.sccache_port"})
                     if "metrics" in t else MetricsFacts()),
            audit_script=self.get(t, "audit_script", k, posix, None),
            pane_memory_max=self.get(t, "pane_memory_max", k, self.pane_memory, PANE_MEMORY_MAX),
            background_memory_max=self.get(t, "background_memory_max", k, self.background_memory, BACKGROUND_MEMORY_MAX),
            shared_dirs=self.get(t, "shared_dirs", k, lambda v, key: self.strlist(v, key, folder), ()))

    def scratch(self, v, key: str) -> ScratchFacts:
        t = self.table(v, key, {"list_after_hours", "delete_after_hours", "report_only"})
        d = ScratchFacts()
        hours = lambda x, kk: self.num(x, kk, 1)  # under an hour, "quiet" says nothing
        listed = self.get(t, "list_after_hours", key, hours, d.list_after_hours)
        deleted = self.get(t, "delete_after_hours", key, hours, d.delete_after_hours)
        if listed > deleted:
            self.fail(f"{key}.list_after_hours", "must not be above delete_after_hours: a folder is listed before it goes")
        return ScratchFacts(listed, deleted, self.get(t, "report_only", key, self.bool_, d.report_only))

    def agy_prune(self, v, key: str, user: str) -> AgyPruneFacts:
        t = self.table(v, key, {"root", "keep_days", "report_only"})
        d = AgyPruneFacts(root=f"/home/{user}/.gemini/antigravity-cli")
        root = self.get(t, "root", key, lambda x, kk: self.posix_abs(x, kk, user), d.root)
        keep_days = self.get(t, "keep_days", key, lambda x, kk: self.num(x, kk, 1), d.keep_days)
        report_only = self.get(t, "report_only", key, self.bool_, d.report_only)
        return AgyPruneFacts(root=root, keep_days=keep_days, report_only=report_only)

    def pane_memory(self, v, key: str) -> int | None:
        if v == "off":
            return None
        what = "'off' or a size of 4G or more such as '12G' (K, M, G or T)"
        size = self.str_(v, key, _CACHE_SIZE, what)
        n = int(size[:-1]) * 1024 ** ("KMGT".index(size[-1]) + 1)
        if n < 4 * 1024 ** 3:  # a typo such as "120M" would kill every pane
            self.fail(key, f"must be {what}")
        return n

    def background_memory(self, v, key: str) -> int | None:
        """As `stile run --memory-max` reads it: 'off' or 'none' in any case, else a size its parser takes, 1G or more."""
        from .runclass import parse_size
        text = self.str_(v, key)
        if text.lower() in ("off", "none"):
            return None
        try:
            n = parse_size(text)
        except Usage:
            n = 0
        if n < 1024 ** 3:  # a typo such as "120M" would kill every background run
            self.fail(key, "must be 'off' or a size of 1G or more such as '8G' (K, M, G or T)")
        return n

    # -- repos
    def repos(self, v, placements: Mapping[str, PlacementFacts]) -> tuple[RepoFacts, ...]:
        if not isinstance(v, list):
            self.fail("repos", "must be an array of tables")
        out, seen = [], set()
        for i, t in enumerate(v):
            k = f"repos[{i}]"
            t = self.table(t, k, {"name", "merge", "placements", "origin", "main", "worktrees", "note", "trim", "auto_remove", "pr_style"},
                           ("name", "merge", "placements", "origin"))
            name = self.str_(t["name"], f"{k}.name", _NAME, "letters, digits, '.', '_' or '-'")
            if name in seen:
                self.fail(f"{k}.name", f"duplicate repo {name!r}")
            seen.add(name)
            merge = t["merge"]
            if merge not in ("pr", "windows", "wsl", "direct"):
                self.fail(f"{k}.merge", 'must be "pr", "windows", "wsl" or "direct"')
            listed = self.strlist(t["placements"], f"{k}.placements", nonempty=True)
            for pl in listed:
                if pl not in PLACEMENTS:
                    self.fail(f"{k}.placements", f"{pl!r} is not a placement")
                if pl not in placements:  # V5
                    self.fail(f"{k}.placements", f"V5: {pl!r} is listed but [placements.{pl}] is not configured")
            if len(set(listed)) != len(listed):
                self.fail(f"{k}.placements", "lists a placement twice")
            if merge not in ("pr", "direct") and merge not in listed:  # V3
                self.fail(f"{k}.merge", f"V3: merge = {merge!r} but the repo does not list that placement")
            origin = self.str_(t["origin"], f"{k}.origin")
            if not origin.startswith("https://github.com/"):
                self.fail(f"{k}.origin", "must start with https://github.com/")
            note = self.get(t, "note", k, lambda v, key: self.str_(v, key, _NOTE, "one line of text, at most 300 characters"), "")
            main = self.get(t, "main", k, lambda v, key: self.str_(v, key, _BRANCH, "a branch name"), "main")
            trim = self.get(t, "trim", k, lambda v, key: self.strlist(v, key, self.trim_glob), ())
            auto_remove = self.get(t, "auto_remove", k, self.bool_, True)

            def pr_style_check(x, key):
                if x not in ("batch", "single"):
                    self.fail(key, 'must be "batch" or "single"')
                return x

            pr_style = self.get(t, "pr_style", k, pr_style_check, None)
            if pr_style is not None and merge != "pr":
                self.fail(f"{k}.pr_style", 'only applies when merge = "pr"')
            wt = self.table(t.get("worktrees", {}), f"{k}.worktrees", set(PLACEMENTS))
            worktrees = {}
            for pl in listed:
                if pl in wt:
                    worktrees[pl] = self.worktree_root(wt[pl], f"{k}.worktrees.{pl}", pl, placements[pl])
                else:
                    worktrees[pl] = _join(pl, placements[pl].repos_root, f"{name}.worktrees")
            for pl in wt:
                if pl not in listed:
                    self.fail(f"{k}.worktrees.{pl}", f"the repo does not list the {pl} placement")
            out.append(RepoFacts(name=name, merge=merge, placements=tuple(listed), origin=origin, main=main,
                                 worktrees=MappingProxyType(worktrees), note=note, trim=trim, auto_remove=auto_remove,
                                 pr_style=pr_style))
        return tuple(out)

    def trim_glob(self, v, key: str) -> str:
        """One `trim` glob: relative to the worktree root, "/" separated, `*` and `?` inside one folder (no `**`), and the last
        component named in full, so a glob can never match `.git` or a whole worktree by wildcard."""
        from . import pathglob
        text = self.str_(v, key)
        if (why := pathglob.problem(text)) is not None:
            self.fail(key, why)
        parts = text.rstrip("/").split("/")
        if "**" in text:
            self.fail(key, "may not use `**`; name each folder level (`*` matches one level)")
        if any(part == ".git" for part in parts):
            self.fail(key, "may not name .git")
        if re.search(r"[*?]", parts[-1]):
            self.fail(key, "must name its last folder in full (no `*` or `?` in the last component)")
        return "/".join(parts)

    def worktree_root(self, v, key: str, p: Placement, facts: PlacementFacts) -> str:
        self.str_(v, key)
        if p == "wsl" and (v == "/mnt" or v.startswith("/mnt/")):  # V2
            self.fail(key, "V2: must not be under /mnt/")
        if p == "windows" and v.lower().startswith("\\\\wsl"):  # V2
            self.fail(key, "V2: must not be a \\\\wsl path")
        return self.win_abs(v, key) if p == "windows" else self.posix_abs(v, key, facts.user)

    # -- guardrails
    def guardrails(self, v) -> GuardFacts:
        k = "guardrails"
        # warn_hours and idle_gap_s are no longer used; machine files that still set them load
        t = self.table(v, k, {"agent_env", "warn_hours", "idle_gap_s", "rules"})
        rules_raw = t.get("rules", [])
        if not isinstance(rules_raw, list):
            self.fail(f"{k}.rules", "must be an array of tables")
        rules, ids = [], set()
        for i, r in enumerate(rules_raw):
            rule = self.rule(r, f"{k}.rules[{i}]")
            if rule.id in ids:  # V4
                self.fail(f"{k}.rules[{i}].id", f"V4: duplicate rule id {rule.id}")
            ids.add(rule.id)
            rules.append(rule)
        return GuardFacts(
            agent_env=self.get(t, "agent_env", k, self.strlist,
                               ("CLAUDECODE", "CODEX_THREAD_ID", "CODEX_SANDBOX", "PI_CODING_AGENT",
                                "ANTIGRAVITY_AGENT")),
            rules=tuple(rules))

    def rule(self, t, k: str) -> Rule:
        t = self.table(t, k, {"id", "placements", "match", "use", "why", "enforcers", "blocks"},
                       ("id", "match", "use", "why"))
        rid = self.str_(t["id"], f"{k}.id", _RULE_ID, "G- followed by capitals, digits and '-'")
        places = self.get(t, "placements", k, lambda v, key: self.subset(v, key, PLACEMENTS), PLACEMENTS)
        match = self.match(t["match"], f"{k}.match")
        derived = _derive_enforcers(match)
        enforcers = self.get(t, "enforcers", k, lambda v, key: self.subset(v, key, ENFORCERS), derived)
        return Rule(id=rid, placements=places, match=match, use=self.str_(t["use"], f"{k}.use"),
                    why=self.str_(t["why"], f"{k}.why"), enforcers=enforcers,
                    blocks=self.get(t, "blocks", k, self.bool_, True))

    def subset(self, v, key: str, universe: tuple[str, ...]) -> tuple[str, ...]:
        items = self.strlist(v, key, nonempty=True)
        for x in items:
            if x not in universe:
                self.fail(key, f"{x!r} is not one of {', '.join(universe)}")
        return tuple(x for x in universe if x in items)

    def argv(self, v, key: str) -> tuple[str, ...]:
        items = self.strlist(v, key)
        if not items:  # V4
            self.fail(key, "V4: an argv prefix must not be empty")
        return items

    def match(self, t, k: str) -> Match:
        t = self.table(t, k, _MATCH_KEYS)
        if not t:
            self.fail(k, "must set a match form")
        if "argv" in t and "argv_any" in t:
            self.fail(f"{k}.argv_any", "cannot be combined with argv: list every prefix in argv_any")
        kw: dict = {}
        if "argv" in t:
            kw["argv"] = self.argv(t["argv"], f"{k}.argv")
        if "argv_any" in t:
            if not isinstance(t["argv_any"], list) or not t["argv_any"]:
                self.fail(f"{k}.argv_any", "must be a non-empty list of argv prefixes")
            kw["argv_any"] = tuple(self.argv(a, f"{k}.argv_any[{i}]") for i, a in enumerate(t["argv_any"]))
        if "flags_any" in t:
            kw["flags_any"] = self.strlist(t["flags_any"], f"{k}.flags_any", nonempty=True)
        if "flags_none" in t:
            if "argv" not in t and "argv_any" not in t:
                self.fail(f"{k}.flags_none", "needs argv or argv_any")
            kw["flags_none"] = self.strlist(t["flags_none"], f"{k}.flags_none", nonempty=True)
        if "reads" in t:
            kw["reads"] = self.strlist(t["reads"], f"{k}.reads", nonempty=True)
        if t.get("target_is_worktree") and "argv" not in t and "argv_any" not in t:
            self.fail(f"{k}.target_is_worktree", "needs argv or argv_any")
        for flag in ("git_head_is_main", "dest_on_other_fs", "repo_on_other_fs", "branch_is_other", "target_is_worktree"):
            if flag in t:
                kw[flag] = self.bool_(t[flag], f"{k}.{flag}")
        if "cwd_under" in t:
            v = self.str_(t["cwd_under"], f"{k}.cwd_under")
            if v != "{other_fs}" and not (v.startswith("/") or _WIN_ABS.match(v) or v.startswith("\\\\")):  # V4
                self.fail(f"{k}.cwd_under", "V4: must be {other_fs} or an absolute path")
            kw["cwd_under"] = v
        if "regex" in t:
            v = self.str_(t["regex"], f"{k}.regex")
            try:
                re.compile(v)
            except re.error as e:
                self.fail(f"{k}.regex", f"is not a valid regular expression: {e}")
            kw["regex"] = v
        return Match(**kw)


def _derive_enforcers(m: Match) -> tuple[str, ...]:
    """Spec 4.6.2: the intersection of what each field of the match allows. The shim evaluates git commands only."""
    allowed = set(ENFORCERS)
    argvs = ([m.argv] if m.argv else []) + list(m.argv_any)
    if argvs:
        if not all(a[0] == "git" for a in argvs):
            allowed.discard("shim")
    elif m.flags_any:
        allowed.discard("shim")
    if m.flags_none or any(getattr(m, f) for f in _FS_PREDICATES + _GIT_STATE_PREDICATES):
        allowed &= {"shim", "claude"}  # codex prefix rules cannot negate
    if m.cwd_under or m.regex or m.reads or m.target_is_worktree:
        allowed &= {"claude"}
    return tuple(e for e in ENFORCERS if e in allowed)
