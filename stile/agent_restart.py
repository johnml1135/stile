"""`stile agents restart`: safely restart bloated `claude` or `agy` panes in place with a fresh context.

Each restart stops the old agent process, launches a fresh-context replacement in the same `herdr` pane (preserving
`cwd`, `CLAUDE_CONFIG_DIR`, and model/effort/permission flags while stripping resume/conversation flags), waits until the
new process is ready, and submits one concise handoff prompt referencing the old session/conversation ID.

All /proc, signal, clock, sleep, and `herdr` calls go through an injectable `RestartDeps` bundle so tests run on every
platform without touching live processes or a real `herdr` server.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import signal
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from . import ram, spawn
from .errors import Usage
from .machine import Machine, Placement

SAFE_STATES = frozenset({"idle", "done"})
STOP_GRACE_S = 10.0
KILL_GRACE_S = 5.0
STOP_POLL_S = 0.2
READY_POLL_S = 0.5
READY_SETTLE_S = 1.5
SUBMIT_VERIFY_S = 1.5
DEFAULT_TIMEOUT_S = 45.0
HERDR_TIMEOUT_S = 15.0

_STRIP_VALUE_FLAGS = frozenset({
    "-r", "--resume", "--conversation", "--session-id",
    "-i", "--prompt-interactive", "-p", "--print", "--prompt",
})
_STRIP_BOOL_FLAGS = frozenset({"-c", "--continue", "--fork-session"})
_VALUE_FLAGS = frozenset({
    "--model",
    "--effort",
    "--mode",
    "--permission-mode",
    "--autocompact",
    "--add-dir",
    "--settings",
    "--mcp-config",
    "--append-system-prompt",
    "--system-prompt",
    "--allowedTools",
    "--allowed-tools",
    "--disallowedTools",
    "--disallowed-tools",
    "--agents",
    "--agent",
    "--max-turns",
    "--output-format",
    "--input-format",
    "--debug-file",
    "--tools",
    "--name",
    "--workspace",
    "--profile",
    "--config",
    "--max-budget-usd",
    "--fallback-model",
    "--project",
    "--log-file",
    "--json-schema",
    "--print-timeout",
    "--hub-port",
})

_RULE_RE = re.compile(r"^\s*[─━═-]{10,}\s*$")
_PROMPT_RE = re.compile(r"^\s*[>❯](.*)$")
# Fresh `agy` shows a short mode-hint placeholder in the composer box until the user types.
# Narrow panes truncate it with `...` or `…` before `(shift+tab to cycle)`.
_PLACEHOLDER_MAX_LEN = 120
_PLACEHOLDER_RE = re.compile(
    r"^[A-Za-z-]+(?:\s+[A-Za-z-]+)?\s+mode:\s+[^>\u276f]*\(shift\+tab to cycle\)$",
    re.IGNORECASE,
)
_ELLIPSIS_RE = re.compile(r"^(.*?)(?:\u2026|\.{3})$")
_TRUNCATED_PLACEHOLDER_MIN_BODY = 5
_KNOWN_MODE_PLACEHOLDERS = (
    "auto mode: edits & safe commands auto-approved (shift+tab to cycle)",
    "accept edits mode: edits auto-approved (shift+tab to cycle)",
    "plan mode: read-only planning (shift+tab to cycle)",
)
_SUBAGENT_COUNT_RE = re.compile(r"\b([1-9]\d*)\s+subagents?\b", re.IGNORECASE)
_SUBAGENT_PANEL_RE = re.compile(r"^\s*●\s*Agent\(")
_AGY_CONV_RE = re.compile(r"\bagy\s+--conversation[= ]([0-9a-fA-F-]{8,})")
_MODAL_PATTERNS = (
    re.compile(r"\bdo you want to proceed\b", re.IGNORECASE),
    re.compile(r"\btrust (this|the) (folder|directory|workspace)\b", re.IGNORECASE),
    re.compile(r"\ballow once\b", re.IGNORECASE),
    re.compile(r"\ballow always\b", re.IGNORECASE),
    re.compile(r"\bpermission required\b", re.IGNORECASE),
    re.compile(r"\bwaiting for approval\b", re.IGNORECASE),
    re.compile(r"\bpress enter to continue\b", re.IGNORECASE),
    re.compile(r"\besc to cancel\b.*\b(enter to (confirm|select)|↑/↓|navigate)\b", re.IGNORECASE),
    re.compile(r"\b(enter to (confirm|select)|↑/↓|navigate)\b.*\besc to cancel\b", re.IGNORECASE),
    re.compile(r"(\[y/N\]|\[Y/n\]|\(y/n\))\s*$"),
)


# ---------------------------------------------------------------- injectable dependencies

@dataclass
class RestartDeps:
    reader: ram.RamReader = field(default_factory=ram.RamReader)
    run: Callable = subprocess.run
    killer: Callable[[int, int], None] = os.kill
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    environ: dict[str, str] = field(default_factory=lambda: dict(os.environ))
    read_json: Callable[[str], dict | None] | None = None
    ram_collector: Callable[..., dict] | None = None


def _default_read_json(path: str) -> dict | None:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


# ---------------------------------------------------------------- helpers

def normalize_pane_id(raw: str) -> str:
    """Strip an optional leading `wsl:` prefix from a pane ID and trim whitespace."""
    pane = raw.strip()
    if pane.startswith("wsl:"):
        pane = pane[4:].strip()
    if not pane:
        raise Usage(f"invalid pane id: {raw!r}")
    return pane


def _parse_session_from_argv(argv: tuple[str, ...] | list[str]) -> str | None:
    args = list(argv)
    i = 1
    while i < len(args):
        tok = args[i]
        for flag in ("--conversation", "--resume", "--session-id"):
            if tok == flag and i + 1 < len(args):
                val = args[i + 1].strip()
                return val or None
            if tok.startswith(flag + "="):
                val = tok.split("=", 1)[1].strip()
                return val or None
        i += 1
    return None


def extract_agy_conversation(text: str) -> str | None:
    """Extract UUID from an `agy --conversation=<uuid>` exit line in pane output."""
    matches = _AGY_CONV_RE.findall(text or "")
    return matches[-1] if matches else None


def find_old_session_id(
    kind: str,
    pid: int,
    argv: tuple[str, ...] | list[str],
    env: dict[str, str] | None,
    herdr_entry: dict | None,
    config_dirs: tuple[str, ...],
    *,
    read_json: Callable[[str], dict | None] | None = None,
) -> str | None:
    """Best-effort lookup of the old session/conversation ID before stopping the agent."""
    rj = read_json or _default_read_json
    if kind == "claude":
        roots: list[str] = []
        cfg = (env or {}).get("CLAUDE_CONFIG_DIR")
        if cfg:
            roots.append(cfg)
        else:
            roots.extend(os.path.expanduser(d) for d in config_dirs)
        for root in roots:
            data = rj(os.path.join(root, "sessions", f"{pid}.json"))
            if isinstance(data, dict):
                sid = data.get("sessionId") or data.get("session_id")
                if isinstance(sid, str) and sid.strip():
                    return sid.strip()
        if isinstance(herdr_entry, dict):
            sess = herdr_entry.get("agent_session")
            if isinstance(sess, dict) and isinstance(sess.get("value"), str) and sess["value"].strip():
                return sess["value"].strip()
        return _parse_session_from_argv(argv)

    # agy
    from_argv = _parse_session_from_argv(argv)
    if from_argv:
        return from_argv
    if isinstance(herdr_entry, dict):
        sess = herdr_entry.get("agent_session")
        if isinstance(sess, dict) and isinstance(sess.get("value"), str) and sess["value"].strip():
            return sess["value"].strip()
    return None


def build_fresh_command(
    kind: str,
    argv: tuple[str, ...] | list[str],
    cwd: str | None = None,
    env: dict[str, str] | None = None,
) -> str:
    """Build a shell command that launches a fresh-context agent, preserving flags/env/cwd and stripping resume flags."""
    args = list(argv)
    if not args:
        cmd_head = [kind]
        rest: list[str] = []
    else:
        base0 = os.path.basename(args[0])
        if base0 in ("node", "nodejs") and len(args) >= 2:
            cmd_head = [args[0], args[1]]
            rest = args[2:]
        else:
            cmd_head = [args[0]]
            rest = args[1:]

    kept: list[str] = []
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok == "--":
            break
        if tok in _STRIP_BOOL_FLAGS:
            i += 1
            continue
        if tok in _STRIP_VALUE_FLAGS:
            # Do not eat the next flag when a value flag such as `-r` or `--resume` is used bare.
            if i + 1 < len(rest) and not rest[i + 1].startswith("-"):
                i += 2
            else:
                i += 1
            continue
        if any(tok.startswith(flag + "=") for flag in _STRIP_VALUE_FLAGS):
            i += 1
            continue
        if tok in _VALUE_FLAGS:
            kept.append(tok)
            if i + 1 < len(rest):
                kept.append(rest[i + 1])
                i += 2
            else:
                i += 1
            continue
        if tok.startswith("-"):
            kept.append(tok)
            i += 1
            continue
        # Bare positional tokens (such as an old initial prompt) are dropped.
        i += 1

    env_prefix: list[str] = []
    if kind == "claude" and env and env.get("CLAUDE_CONFIG_DIR"):
        env_prefix.append(f"CLAUDE_CONFIG_DIR={shlex.quote(env['CLAUDE_CONFIG_DIR'])}")

    launch = " ".join([*env_prefix, *(shlex.quote(x) for x in [*cmd_head, *kept])])
    if cwd:
        return f"cd {shlex.quote(cwd)} && {launch}"
    return launch


def default_handoff_prompt(kind: str, old_swap_mb: float, old_rss_mb: float, old_session_id: str | None) -> str:
    """Concise handoff prompt for the fresh-context replacement."""
    sid = old_session_id or "unknown"
    return (
        f"Fresh-context RAM-reclaim restart in this pane (freed {old_swap_mb:.0f} MB swap, "
        f"{old_rss_mb:.0f} MB RSS). Continue your role from your state files and current workspace; "
        f"old {kind} session id was {sid} (check only if needed)."
    )


# ---------------------------------------------------------------- safety checks

def _find_composer_box(lines: list[str]) -> tuple[int, int, list[str]] | None:
    """Scan horizontal-rule pairs bottom-up to locate the composer box containing a `_PROMPT_RE` line."""
    rules = [idx for idx, line in enumerate(lines) if _RULE_RE.match(line)]
    for j in range(len(rules) - 2, -1, -1):
        top, bot = rules[j], rules[j + 1]
        box = lines[top + 1:bot]
        if any(_PROMPT_RE.match(line) for line in box):
            return top, bot, box
    return None


def _is_placeholder(text: str) -> bool:
    stripped = text.strip()
    if not stripped or len(stripped) > _PLACEHOLDER_MAX_LEN or ">" in stripped or "❯" in stripped:
        return False
    if _PLACEHOLDER_RE.match(stripped):
        return True
    m = _ELLIPSIS_RE.match(stripped)
    if not m:
        return False
    prefix = m.group(1).rstrip().lower()
    if "mode:" not in prefix:
        return False
    body = prefix.split("mode:", 1)[1].strip()
    if len(body) < _TRUNCATED_PLACEHOLDER_MIN_BODY:
        return False
    return any(full.startswith(prefix) for full in _KNOWN_MODE_PLACEHOLDERS)


def _box_has_draft(box: list[str]) -> bool:
    for idx, line in enumerate(box):
        m = _PROMPT_RE.match(line)
        if m:
            parts = [p for p in (m.group(1).strip(), *(extra.strip() for extra in box[idx + 1:])) if p]
            if not parts:
                return False
            return not _is_placeholder(" ".join(parts))
    return False


def _composer_has_draft(lines: list[str]) -> bool:
    """Return True if the composer prompt (`>` or `❯`) contains non-empty user text."""
    found = _find_composer_box(lines)
    if found is not None:
        return _box_has_draft(found[2])
    tail = lines[-12:]
    for line in reversed(tail):
        m = _PROMPT_RE.match(line)
        if m:
            text = m.group(1).strip()
            return bool(text) and not _is_placeholder(text)
    return False


def _has_framed_empty_composer(text: str) -> bool:
    """Return True when the pane shows a framed composer box with an empty prompt (`>` or `❯`)."""
    found = _find_composer_box(text.splitlines())
    if found is None:
        return False
    return not _box_has_draft(found[2])


def _has_modal(lines: list[str]) -> bool:
    """Return True if a modal/approval/question dialog is visible (skipping assistant prose above a composer box)."""
    found = _find_composer_box(lines)
    if found is not None:
        zone_text = "\n".join(lines[found[0]:])
    else:
        zone_text = "\n".join(lines[-12:])
    return any(pat.search(zone_text) for pat in _MODAL_PATTERNS)


def check_screen_safety(text: str | None) -> list[str]:
    """Inspect a pane's visible screen text for drafts, active subagents, or modal dialogs."""
    if not text:
        return []
    lines = text.splitlines()
    reasons: list[str] = []

    if _composer_has_draft(lines):
        reasons.append("unsent draft in composer")

    footer = "\n".join(lines[-6:])
    m_sub = _SUBAGENT_COUNT_RE.search(footer)
    if m_sub:
        reasons.append(f"active subagent indicator ({m_sub.group(0)})")
    elif any(_SUBAGENT_PANEL_RE.match(line) for line in lines[-8:]):
        reasons.append("active subagent panel visible")

    if _has_modal(lines):
        reasons.append("modal/approval/question dialog visible")

    return reasons


def find_live_children(pid: int, reader: ram.RamReader) -> list[tuple[int, str]]:
    """Direct non-zombie children of `pid`, excluding processes already placed in non-agent slices/run scopes."""
    children: list[tuple[int, str]] = []
    for cpid in reader.pids():
        if cpid == pid:
            continue
        st = reader.stat_info(cpid)
        if st is None:
            continue
        state, ppid, _ = st
        if ppid != pid or state == "Z":
            continue
        cg = reader.cgroup(cpid) or ""
        if ram._is_other_slice(cg):
            continue
        children.append((cpid, reader.comm(cpid) or "?"))
    return children


# ---------------------------------------------------------------- herdr calls

def herdr_pane_read(pane: str, *, lines: int = 30, run=subprocess.run, source: str = "visible") -> str | None:
    """Read terminal text from a `herdr` pane; returns None if unavailable or on error."""
    try:
        r = run(
            ["herdr", "pane", "read", pane, "--source", source, "--lines", str(lines), "--format", "text"],
            capture_output=True,
            text=True,
            timeout=HERDR_TIMEOUT_S,
            stdin=subprocess.DEVNULL,
            **spawn.kw(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None


def herdr_pane_run(pane: str, cmd: str, *, run=subprocess.run) -> tuple[bool, str]:
    """Run a shell command in a `herdr` pane."""
    try:
        r = run(
            ["herdr", "pane", "run", pane, cmd],
            capture_output=True,
            text=True,
            timeout=HERDR_TIMEOUT_S,
            stdin=subprocess.DEVNULL,
            **spawn.kw(),
        )
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"{type(e).__name__}: {e}"
    if r.returncode != 0:
        err = (r.stderr or r.stdout or "").strip()
        return False, f"exit {r.returncode}" + (f": {err[:200]}" if err else "")
    return True, ""


def herdr_agent_prompt(pane: str, text: str, *, run=subprocess.run) -> tuple[bool, str]:
    """Submit a single prompt to an agent pane via `herdr agent prompt`."""
    try:
        r = run(
            ["herdr", "agent", "prompt", pane, text],
            capture_output=True,
            text=True,
            timeout=HERDR_TIMEOUT_S,
            stdin=subprocess.DEVNULL,
            **spawn.kw(),
        )
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"{type(e).__name__}: {e}"
    if r.returncode != 0:
        err = (r.stderr or r.stdout or "").strip()
        return False, f"exit {r.returncode}" + (f": {err[:200]}" if err else "")
    return True, ""


def herdr_pane_send_keys(pane: str, *keys: str, run=subprocess.run) -> tuple[bool, str]:
    """Send one or more key presses to a `herdr` pane."""
    try:
        r = run(
            ["herdr", "pane", "send-keys", pane, *keys],
            capture_output=True,
            text=True,
            timeout=HERDR_TIMEOUT_S,
            stdin=subprocess.DEVNULL,
            **spawn.kw(),
        )
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"{type(e).__name__}: {e}"
    if r.returncode != 0:
        err = (r.stderr or r.stdout or "").strip()
        return False, f"exit {r.returncode}" + (f": {err[:200]}" if err else "")
    return True, ""


# ---------------------------------------------------------------- process lifecycle

def _pid_alive(pid: int, reader: ram.RamReader) -> bool:
    st = reader.stat_info(pid)
    return st is not None and st[0] != "Z"


def stop_process(
    pid: int,
    *,
    force: bool,
    deps: RestartDeps,
    grace_s: float = STOP_GRACE_S,
    kill_grace_s: float = KILL_GRACE_S,
) -> tuple[bool, str]:
    """Send SIGTERM, wait up to `grace_s`, optionally SIGKILL if `force`. Returns (stopped, detail)."""
    sigterm = getattr(signal, "SIGTERM", 15)
    sigkill = getattr(signal, "SIGKILL", None)
    try:
        deps.killer(pid, sigterm)
    except ProcessLookupError:
        return True, "already exited"
    except OSError as e:
        return False, f"SIGTERM failed: {e}"

    deadline = deps.clock() + grace_s
    while deps.clock() < deadline:
        if not _pid_alive(pid, deps.reader):
            return True, "stopped (SIGTERM)"
        deps.sleep(STOP_POLL_S)
    if not _pid_alive(pid, deps.reader):
        return True, "stopped (SIGTERM)"

    if not force or sigkill is None:
        return False, f"process {pid} still alive after {grace_s:g}s SIGTERM (pass --force to allow SIGKILL)"

    try:
        deps.killer(pid, sigkill)
    except ProcessLookupError:
        return True, "stopped (exited before SIGKILL)"
    except OSError as e:
        return False, f"SIGKILL failed: {e}"

    kill_deadline = deps.clock() + kill_grace_s
    while deps.clock() < kill_deadline:
        if not _pid_alive(pid, deps.reader):
            return True, "stopped (SIGKILL)"
        deps.sleep(STOP_POLL_S)
    if not _pid_alive(pid, deps.reader):
        return True, "stopped (SIGKILL)"
    return False, f"process {pid} still alive after SIGKILL"


def _find_agent_in_pane(pane_id: str, pane_env: tuple[str, ...], reader: ram.RamReader, exclude_pid: int | None = None) -> tuple[int, str] | None:
    for pid in reader.pids():
        if pid == exclude_pid:
            continue
        st = reader.stat_info(pid)
        if st is None or st[0] == "Z":
            continue
        comm = reader.comm(pid) or ""
        argv = reader.argv(pid) or []
        kind = ram.detect_agent_kind(comm, argv)
        if kind is None:
            continue
        cg = reader.cgroup(pid) or ""
        env = None
        if not (cg and ram.cpureport.pane_of(cg)) and not ram._is_other_slice(cg):
            env = reader.environ(pid)
        if ram._pane_for_proc(cg, env, pane_env) == pane_id:
            return pid, kind
    return None


def wait_for_agent_ready(
    pane_id: str,
    old_pid: int,
    pane_env: tuple[str, ...],
    timeout_s: float,
    deps: RestartDeps,
) -> tuple[int | None, bool]:
    """Poll until a fresh agent PID (!= old_pid) appears in `pane_id` with a framed empty composer and no modal.

    Does not gate on `agent_session.value`: `herdr` keeps the old session ID until the fresh agent receives its first
    prompt and starts a new conversation.
    """
    deadline = deps.clock() + timeout_s
    new_pid: int | None = None
    while True:
        if new_pid is None:
            found = _find_agent_in_pane(pane_id, pane_env, deps.reader, exclude_pid=old_pid)
            if found is not None:
                new_pid = found[0]
        if new_pid is not None:
            h_agents = ram.fetch_herdr_map("agent", "agents", run=deps.run)
            entry = h_agents.get(pane_id)
            herdr_ok = entry is None or entry.get("agent_status") in ("idle", "done")
            if herdr_ok:
                screen = herdr_pane_read(pane_id, lines=30, run=deps.run)
                if screen and _has_framed_empty_composer(screen) and not _has_modal(screen.splitlines()):
                    return new_pid, True
        if deps.clock() >= deadline:
            return new_pid, False
        deps.sleep(READY_POLL_S)


# ---------------------------------------------------------------- per-pane evaluation & restart

def _collect(m: Machine, p: Placement, deps: RestartDeps, herdr_agents=None, herdr_panes=None) -> dict:
    collector = deps.ram_collector or ram.collect_ram
    return collector(
        m,
        p,
        reader=deps.reader,
        herdr_agents=herdr_agents,
        herdr_panes=herdr_panes,
        run=deps.run,
    )


def evaluate_pane(
    pane_id: str,
    pane_row: dict | None,
    herdr_agents: dict[str, dict],
    herdr_panes: dict[str, dict],
    *,
    force: bool,
    deps: RestartDeps,
) -> tuple[list[str], bool]:
    """Return (reasons, hard_block). `hard_block` is True for checks that even `--force` never overrides."""
    raw_self = deps.environ.get("HERDR_PANE_ID")
    if raw_self:
        try:
            if normalize_pane_id(raw_self) == pane_id:
                return ["cannot restart self pane"], True
        except Usage:
            pass

    if pane_id not in herdr_agents and pane_id not in herdr_panes and pane_row is None:
        return [f"pane {pane_id} not found"], True

    if pane_row is None or pane_row.get("kind") not in ("claude", "agy") or not pane_row.get("pid"):
        return [f"pane {pane_id} has no live claude/agy process"], True

    old_pid = int(pane_row["pid"])
    live_comm = deps.reader.comm(old_pid) or ""
    live_argv = deps.reader.argv(old_pid)
    if live_argv is None or ram.detect_agent_kind(live_comm, live_argv) not in ("claude", "agy"):
        return [f"pid {old_pid} in pane {pane_id} is not a verified claude/agy process"], True

    reasons: list[str] = []
    h_agent = herdr_agents.get(pane_id) or {}
    state = h_agent.get("agent_status") or pane_row.get("state")
    if not force and state not in SAFE_STATES:
        reasons.append(f"agent state is {state!r} (expected one of {sorted(SAFE_STATES)})")

    if not force:
        screen = herdr_pane_read(pane_id, lines=30, run=deps.run)
        if screen is None:
            reasons.append("cannot read pane screen to verify safety (pass --force to override)")
        else:
            reasons.extend(check_screen_safety(screen))

    if not force:
        children = find_live_children(pane_row["pid"], deps.reader)
        if children:
            desc = ", ".join(f"{comm}({cpid})" for cpid, comm in children[:4])
            more = f" +{len(children) - 4} more" if len(children) > 4 else ""
            reasons.append(f"agent has live child process(es): {desc}{more}")

    return reasons, False


def _prompt_stuck_in_composer(pane_id: str, deps: RestartDeps) -> bool:
    """Return True if the pane is confirmed idle/done with non-placeholder text in its framed composer box."""
    h_agents = ram.fetch_herdr_map("agent", "agents", run=deps.run)
    entry = h_agents.get(pane_id)
    if entry is None or entry.get("agent_status") not in SAFE_STATES:
        return False
    screen = herdr_pane_read(pane_id, lines=30, run=deps.run)
    if not screen:
        return False
    lines = screen.splitlines()
    if _has_modal(lines):
        return False
    found = _find_composer_box(lines)
    if found is None:
        return False
    return _box_has_draft(found[2])


def restart_one_pane(
    pane_id: str,
    pane_row: dict | None,
    herdr_agents: dict[str, dict],
    herdr_panes: dict[str, dict],
    m: Machine,
    p: Placement,
    *,
    dry_run: bool,
    force: bool,
    prompt_override: str | None,
    timeout_s: float,
    deps: RestartDeps,
    settle_s: float = READY_SETTLE_S,
    submit_verify_s: float = SUBMIT_VERIFY_S,
) -> dict:
    """Validate safety checks and (unless dry_run) restart one pane with a fresh context."""
    reasons, hard_block = evaluate_pane(
        pane_id, pane_row, herdr_agents, herdr_panes, force=force, deps=deps,
    )
    if reasons:
        return {
            "pane": pane_id,
            "status": "skipped",
            "hard_block": hard_block,
            "swap_mb": pane_row["swap_mb"] if pane_row else 0.0,
            "rss_mb": pane_row["rss_mb"] if pane_row else 0.0,
            "reasons": reasons,
        }

    assert pane_row is not None
    old_pid = int(pane_row["pid"])
    kind = str(pane_row["kind"])
    old_swap_mb = float(pane_row["swap_mb"])
    old_rss_mb = float(pane_row["rss_mb"])
    cwd = deps.reader.cwd(old_pid)
    argv = deps.reader.argv(old_pid)
    if not argv:
        return {
            "pane": pane_id,
            "status": "error",
            "kind": kind,
            "old_pid": old_pid,
            "old_swap_mb": old_swap_mb,
            "old_rss_mb": old_rss_mb,
            "old_session_id": None,
            "error": f"cannot read cmdline for pid {old_pid} (process may have exited)",
        }
    env = deps.reader.environ(old_pid) or {}
    h_agent = herdr_agents.get(pane_id)
    old_session_id = find_old_session_id(
        kind, old_pid, argv, env, h_agent, m.agents.config_dirs, read_json=deps.read_json,
    )
    launch_cmd = build_fresh_command(kind, argv, cwd=cwd, env=env)

    if dry_run:
        return {
            "pane": pane_id,
            "status": "planned",
            "kind": kind,
            "old_pid": old_pid,
            "old_swap_mb": old_swap_mb,
            "old_rss_mb": old_rss_mb,
            "old_session_id": old_session_id,
            "cwd": cwd,
            "command": launch_cmd,
        }

    stopped, stop_detail = stop_process(old_pid, force=force, deps=deps)
    if not stopped:
        return {
            "pane": pane_id,
            "status": "error",
            "kind": kind,
            "old_pid": old_pid,
            "old_swap_mb": old_swap_mb,
            "old_rss_mb": old_rss_mb,
            "old_session_id": old_session_id,
            "error": stop_detail,
        }

    if kind == "agy" and not old_session_id:
        exit_text = herdr_pane_read(pane_id, lines=10, run=deps.run, source="recent")
        if exit_text:
            old_session_id = extract_agy_conversation(exit_text)

    launched, launch_err = herdr_pane_run(pane_id, launch_cmd, run=deps.run)
    if not launched:
        return {
            "pane": pane_id,
            "status": "error",
            "kind": kind,
            "old_pid": old_pid,
            "old_swap_mb": old_swap_mb,
            "old_rss_mb": old_rss_mb,
            "old_session_id": old_session_id,
            "stop_detail": stop_detail,
            "error": f"failed to launch fresh agent: {launch_err}",
        }

    new_pid, ready = wait_for_agent_ready(pane_id, old_pid, m.agents.pane_env, timeout_s, deps)
    if not ready:
        return {
            "pane": pane_id,
            "status": "error",
            "kind": kind,
            "old_pid": old_pid,
            "new_pid": new_pid,
            "old_swap_mb": old_swap_mb,
            "old_rss_mb": old_rss_mb,
            "old_session_id": old_session_id,
            "stop_detail": stop_detail,
            "prompt_sent": False,
            "error": f"timed out after {timeout_s:g}s waiting for fresh agent to become ready",
        }

    if settle_s > 0:
        deps.sleep(settle_s)

    prompt_text = prompt_override if prompt_override is not None else default_handoff_prompt(
        kind, old_swap_mb, old_rss_mb, old_session_id,
    )
    prompt_ok, prompt_err = herdr_agent_prompt(pane_id, prompt_text, run=deps.run)
    enter_retried = False
    if prompt_ok:
        if submit_verify_s > 0:
            deps.sleep(submit_verify_s)
        if _prompt_stuck_in_composer(pane_id, deps):
            enter_retried = True
            key_ok, key_err = herdr_pane_send_keys(pane_id, "enter", run=deps.run)
            if not key_ok:
                prompt_ok = False
                prompt_err = f"prompt left unsubmitted in composer; Enter retry failed: {key_err}"
            else:
                if submit_verify_s > 0:
                    deps.sleep(submit_verify_s)
                if _prompt_stuck_in_composer(pane_id, deps):
                    prompt_ok = False
                    prompt_err = "prompt remained unsubmitted in composer after pressing Enter"
    result = {
        "pane": pane_id,
        "status": "restarted" if prompt_ok else "partial",
        "kind": kind,
        "old_pid": old_pid,
        "new_pid": new_pid,
        "old_swap_mb": old_swap_mb,
        "old_rss_mb": old_rss_mb,
        "old_session_id": old_session_id,
        "stop_detail": stop_detail,
        "prompt_sent": prompt_ok,
    }
    if enter_retried:
        result["enter_retried"] = True
    if not prompt_ok:
        result["prompt_error"] = prompt_err
    return result


# ---------------------------------------------------------------- orchestration & rendering

def run_restart(
    m: Machine,
    p: Placement,
    *,
    panes: list[str],
    until_open: bool,
    dry_run: bool,
    force: bool,
    prompt_override: str | None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    deps: RestartDeps | None = None,
) -> dict:
    """Execute explicit pane restarts or `--until-open` reclaim loop."""
    if not panes and not until_open:
        raise Usage("stile agents restart requires one or more PANE ids or --until-open")
    if timeout_s <= 0:
        raise Usage("--timeout must be > 0")

    d = deps or RestartDeps()
    herdr_agents = ram.fetch_herdr_map("agent", "agents", run=d.run)
    herdr_panes = ram.fetch_herdr_map("pane", "panes", run=d.run)
    before = _collect(m, p, d, herdr_agents=herdr_agents, herdr_panes=herdr_panes)
    pane_map = {row["pane"]: row for row in before["panes"]}

    restarted: list[dict] = []
    skipped: list[dict] = []
    planned: list[dict] = []
    errors: list[dict] = []

    if until_open and before["gate"]["normal"]["status"] == "OPEN":
        return {
            "status": "already_open",
            "mode": "until-open",
            "dry_run": dry_run,
            "before": {"host": before["host"], "gate": before["gate"]},
            "after": {"host": before["host"], "gate": before["gate"]},
            "restarted": [],
            "planned": [],
            "skipped": [],
            "errors": [],
            "gate_opened": True,
            "_exit": 0,
        }

    if until_open:
        targets = [row["pane"] for row in before["panes"] if row.get("kind") in ("claude", "agy")]
        # Preserve any explicit panes first if the caller passed both.
        if panes:
            explicit = list(dict.fromkeys(normalize_pane_id(x) for x in panes))
            targets = explicit + [t for t in targets if t not in explicit]
    else:
        targets = list(dict.fromkeys(normalize_pane_id(x) for x in panes))

    after = before
    for idx, pane_id in enumerate(targets):
        if idx > 0 and not dry_run:
            herdr_agents = ram.fetch_herdr_map("agent", "agents", run=d.run)
            herdr_panes = ram.fetch_herdr_map("pane", "panes", run=d.run)
            fresh = _collect(m, p, d, herdr_agents=herdr_agents, herdr_panes=herdr_panes)
            pane_map = {row["pane"]: row for row in fresh["panes"]}
        row = pane_map.get(pane_id)
        outcome = restart_one_pane(
            pane_id,
            row,
            herdr_agents,
            herdr_panes,
            m,
            p,
            dry_run=dry_run,
            force=force,
            prompt_override=prompt_override,
            timeout_s=timeout_s,
            deps=d,
        )
        st = outcome["status"]
        if st == "restarted":
            restarted.append(outcome)
        elif st == "partial":
            restarted.append(outcome)
            errors.append(outcome)
        elif st == "planned":
            planned.append(outcome)
        elif st == "skipped":
            skipped.append(outcome)
        else:
            errors.append(outcome)

        if until_open and not dry_run:
            if st == "error":
                after = _collect(m, p, d)
                break
            if st in ("restarted", "partial"):
                after = _collect(m, p, d)
                if after["gate"]["normal"]["status"] == "OPEN":
                    break

    if not dry_run and (restarted or errors) and after is before:
        after = _collect(m, p, d)

    gate_opened = after["gate"]["normal"]["status"] == "OPEN"
    has_error = bool(errors) or (not until_open and not dry_run and bool(skipped))
    if dry_run:
        status = "dry_run"
    elif errors:
        status = "error"
    elif until_open:
        status = "open" if gate_opened else "exhausted"
    elif skipped:
        status = "skipped"
    else:
        status = "ok"

    return {
        "status": status,
        "mode": "until-open" if until_open else "explicit",
        "dry_run": dry_run,
        "before": {"host": before["host"], "gate": before["gate"]},
        "after": {"host": after["host"], "gate": after["gate"]},
        "restarted": restarted,
        "planned": planned,
        "skipped": skipped,
        "errors": errors,
        "gate_opened": gate_opened,
        "_exit": 1 if has_error else 0,
    }


def render(result: dict) -> str:
    if result["status"] == "already_open":
        return "normal admission gate is already OPEN; nothing restarted.\n"

    lines: list[str] = []
    bh = result["before"]["host"]
    bg = result["before"]["gate"]["normal"]
    lines.append(
        f"Before: swap {bh['swap_used_mb']:,.1f}/{bh['swap_total_mb']:,.1f} MB ({bh['swap_used_pct']:.1f}%), "
        f"RAM {bh['mem_available_mb']:,.1f} MB free, normal gate {bg['status']}"
    )

    for r in result["planned"]:
        lines.append(
            f"  [dry-run] would restart {r['pane']} ({r['kind']} pid {r['old_pid']}, "
            f"{r['old_swap_mb']:.1f} MB swap, {r['old_rss_mb']:.1f} MB RSS) -> {r['command']}"
        )
    for r in result["restarted"]:
        note = "prompt sent" if r.get("prompt_sent") else f"prompt FAILED: {r.get('prompt_error')}"
        lines.append(
            f"  restarted {r['pane']} ({r['kind']} {r['old_pid']} -> {r['new_pid']}, "
            f"old {r['old_swap_mb']:.1f} MB swap / {r['old_rss_mb']:.1f} MB RSS, "
            f"old session {r.get('old_session_id') or 'unknown'}; {note})"
        )
    for r in result["skipped"]:
        lines.append(f"  skipped {r['pane']}: {'; '.join(r['reasons'])}")
    for r in result["errors"]:
        if r.get("status") != "partial":
            lines.append(f"  error {r['pane']}: {r.get('error', 'unknown error')}")

    if not result["dry_run"] and (result["restarted"] or result["errors"]) and result.get("after"):
        ah = result["after"]["host"]
        ag = result["after"]["gate"]["normal"]
        lines.append(
            f"After:  swap {ah['swap_used_mb']:,.1f}/{ah['swap_total_mb']:,.1f} MB ({ah['swap_used_pct']:.1f}%), "
            f"RAM {ah['mem_available_mb']:,.1f} MB free, normal gate {ag['status']}"
        )
    elif result["mode"] == "until-open" and not result["dry_run"] and not result["gate_opened"] and not result["errors"]:
        lines.append("No safe candidates remain; normal gate is still BLOCKED.")

    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- CLI wiring

def configure_restart(sub: argparse.ArgumentParser) -> None:
    """Add `stile agents restart` arguments to the `agents` parser."""
    sub.add_argument(
        "panes",
        nargs="*",
        metavar="PANE",
        help="with restart: pane id(s) to restart (e.g. w3:p84 or wsl:w3:p84)",
    )
    sub.add_argument(
        "--until-open",
        action="store_true",
        help="with restart: restart bloated safe panes one at a time until the normal admission gate opens",
    )
    sub.add_argument(
        "--force",
        action="store_true",
        help="with restart: override working/draft/modal/child checks and allow SIGKILL (never overrides self-pane)",
    )
    sub.add_argument(
        "--prompt-file",
        metavar="PATH",
        help="with restart: read the handoff prompt text from PATH instead of the default concise prompt",
    )
    sub.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_S,
        metavar="SECS",
        help=f"with restart: seconds to wait for the fresh agent to become ready (default {DEFAULT_TIMEOUT_S:g})",
    )


def cmd_restart(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    prompt_override: str | None = None
    prompt_file = getattr(args, "prompt_file", None)
    if prompt_file:
        try:
            with open(prompt_file, encoding="utf-8") as f:
                prompt_override = f.read().strip()
        except OSError as e:
            raise Usage(f"cannot read --prompt-file {prompt_file!r}: {e}") from e
        if not prompt_override:
            raise Usage(f"--prompt-file {prompt_file!r} is empty")

    result = run_restart(
        m,
        p,
        panes=list(getattr(args, "panes", None) or []),
        until_open=bool(getattr(args, "until_open", False)),
        dry_run=bool(getattr(args, "dry_run", False)),
        force=bool(getattr(args, "force", False)),
        prompt_override=prompt_override,
        timeout_s=float(getattr(args, "timeout", DEFAULT_TIMEOUT_S)),
    )
    exit_code = result.pop("_exit", 0)
    return {"restart": result, "text": render(result), "_exit": exit_code}
