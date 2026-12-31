"""stile doctor: the Windows and WSL host checks (spec 4.8, D-W1..D-W12 and D-L1..D-L17).

Every read goes through the DoctorCtx fakes `registry`, `systemctl`, `probe` and `powershell` (plus the generic
`run`, `read_file` and `exists`), so no test touches the real registry, .wslconfig, systemd, VHDX or a port. A read
that needs elevation raises PermissionError (or prints Windows' "must be an administrator" text) and the check
answers `unknown`, never `fail`. doctor.py imports this module and registers CHECKS; this module imports doctor only
lazily, so either can be imported first.

Contracts of the fakes:
  registry(key) -> {subkey_name: {value_name: value}} for the children of HKCU\\<key>, or None
  systemctl(args) -> stdout of `systemctl <args>`
  probe(host, port) -> True when a TCP connect succeeds
  powershell(cmd) -> stdout; PermissionError when the read needs elevation
"""
from __future__ import annotations

import json
import ntpath
import os
import posixpath
import re
import shutil
import tomllib
from collections.abc import Callable

from . import gitx, paths as paths_mod
from .machine import Machine, Placement

GIB = 2 ** 30
LXSS = r"Software\Microsoft\Windows\CurrentVersion\Lxss"
_DIGEST = re.compile(r"machine\.toml ([0-9a-f]{8})")
_ELEVATION = re.compile(r"must be an administrator|requires elevation|access (is )?denied", re.IGNORECASE)
_VERDICT = re.compile(r"^verdict:[ \t]*(block|warn|allow|pass)[ \t]*$", re.MULTILINE)
_SESSION_MATCHER = "startup|resume|clear|compact"


def _res(id, where, status, summary, fix=None, **detail):
    from .doctor import CheckResult
    return CheckResult(id, where, status, summary, detail, fix)


def _wn(s: str) -> str:
    s = s.replace("/", "\\")
    return ntpath.normcase(ntpath.normpath(s.removeprefix("\\\\?\\")))


def _text(ctx, path: str) -> str | None:
    raw = ctx.read_file(path)
    return None if raw is None else raw.decode("utf-8", "replace")


def _ini(text: str) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    section = ""
    for line in text.splitlines():
        line = line.strip()
        if not line or line[0] in "#;":
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip().lower()
            out.setdefault(section, {})
        elif "=" in line:
            k, v = line.split("=", 1)
            out.setdefault(section, {})[k.strip().lower()] = v.split("#", 1)[0].strip().strip('"').lower()
    return out


_Q_BRIDGE_STATE = "(Get-ScheduledTask -TaskPath '\\stile\\' -TaskName 'bridge').State"
_Q_DAEMON_CMDLINE = "(Get-CimInstance Win32_Process -Filter \"Name='git.exe' AND CommandLine LIKE '%daemon%'\").CommandLine"
_Q_USER_PATH = "[Environment]::GetEnvironmentVariable('Path','User')"
_Q_DEFENDER = "(Get-MpPreference).ExclusionPath -join \"`n\""
_Q_DISK_GUARD = "(Get-ScheduledTask -TaskName 'HerdrDiskGuard' -ErrorAction SilentlyContinue).State"


def _q_free(root: str) -> str:
    return f"(Get-PSDrive -Name {root[:1]}).Free"


def _q_size(vhdx: str) -> str:
    return f"(Get-Item -LiteralPath '{vhdx}').Length"


def _ps(ctx, cmd: str) -> str:
    out = ctx.powershell(cmd) or ""
    if _ELEVATION.search(out) and len(out) < 300:
        raise PermissionError(out.strip())
    return out


def _int(s: str) -> int | None:
    try:
        return int(s.strip())
    except ValueError:
        return None


def _first_repo(m: Machine, served_by: Placement):
    return next((r for r in m.repos if served_by in r.placements), None)


def _ls_remote(ctx, m: Machine, p: Placement, url: str) -> bool:
    return ctx.run([gitx.real_git(m, p), "ls-remote", url], 30.0).code == 0


def _worst(statuses: list[str]) -> str:
    for s in ("fail", "unknown", "warn"):
        if s in statuses:
            return s
    return "ok"


# ---- Windows -------------------------------------------------------------------------------------------------

def check_dw1(m, p, ctx):
    port = m.placements["windows"].bridge_port
    problems = []
    try:
        state = _ps(ctx, _Q_BRIDGE_STATE).strip()
        cmdline = _ps(ctx, _Q_DAEMON_CMDLINE)
    except PermissionError as e:
        return _res("D-W1", p, "unknown", f"the bridge task could not be read without elevation ({e})")
    if state != "Running":
        problems.append(f"task \\stile\\bridge is {state or 'absent'}, not Running")
    if not ctx.probe("127.0.0.1", port):
        problems.append(f"127.0.0.1:{port} does not accept")
    repo = _first_repo(m, "windows")
    if repo and not _ls_remote(ctx, m, "windows", repo.bridge_url(m, "windows")):
        problems.append(f"git ls-remote {repo.bridge_url(m, 'windows')} fails")
    for flag in ("--disable=receive-pack", "--listen=127.0.0.1"):
        if flag not in cmdline:
            problems.append(f"the daemon's command line lacks {flag}")
    if problems:
        return _res("D-W1", p, "fail", "; ".join(problems), "stile install --user, then schtasks /Run /TN \\stile\\bridge")
    return _res("D-W1", p, "ok", f"the bridge task runs and serves 127.0.0.1:{port}, receive-pack disabled")


def check_dw2(m, p, ctx):
    # Spec deviation (controller ruling): the L-to-W relay execs the Windows python directly with a -c stub that puts
    # <app> on sys.path, so stile.cmd is not the relay target. Check the python and the importable app copy instead.
    facts = m.placements["windows"]
    problems = []
    if not ctx.exists(facts.python):
        problems.append(f"{facts.python} does not exist")
    else:
        r = ctx.run([facts.python, "--version"], 30.0)
        v = re.search(r"Python (\d+)\.(\d+)", r.out + r.err)
        if not v or (int(v.group(1)), int(v.group(2))) < (3, 13):
            problems.append(f"{facts.python} is not Python 3.13 or later")
    app = paths_mod.paths_for("windows", ctx.env).app
    if not ctx.exists(ntpath.join(app, "current", "stile", "__init__.py")):
        problems.append(f"stile is not importable from {ntpath.join(app, 'current')}")
    if problems:
        return _res("D-W2", p, "fail", "; ".join(problems), "stile install --user")
    return _res("D-W2", p, "ok", "python is 3.13 or later and stile is importable from the app copy")


def check_dw3(m, p, ctx):
    pp = paths_mod.paths_for("windows", ctx.env)
    d8, problems = m.digest[:8], []
    try:
        user_path = _ps(ctx, _Q_USER_PATH)
    except PermissionError as e:
        return _res("D-W3", p, "unknown", f"the User PATH could not be read ({e})")
    if _wn(pp.bin) not in [_wn(x.strip()) for x in user_path.split(";") if x.strip()]:
        problems.append(f"{pp.bin} is not on the User PATH")
    gb = pp.git_bash_bin
    cfg = _text(ctx, ntpath.join(gb, "git.exe.stile"))
    if not ctx.exists(ntpath.join(gb, "git.exe")) or cfg is None or f"machine.toml {d8}" not in cfg:
        problems.append("the Git Bash git.exe launcher or its config is absent or carries an old digest")
    if ctx.exists(ntpath.join(gb, "git")):
        problems.append(f"the old extensionless {ntpath.join(gb, 'git')} is still there (Windows cannot run it)")
    prof = _text(ctx, pp.pwsh_profile)
    if prof is None or f"machine.toml {d8}" not in prof:
        problems.append("the pwsh profile block is absent or carries an old digest")
    mode = (ctx.guard_status() or {}).get("mode", "block")
    r = ctx.run([ntpath.join(pp.bin, "stile.cmd"), "guard", "check", "--", "git", "worktree", "prune"], 30.0)
    got = _VERDICT.search(r.out)  # Task 13 prints a standalone first line `verdict: <block|warn|allow|pass>`
    want = "warn" if mode == "warn" else "block"
    if not got or got.group(1) != want:
        problems.append(f"stile guard check -- git worktree prune did not answer {want}")
    if problems:
        return _res("D-W3", p, "fail", "; ".join(problems), "stile install --user")
    return _res("D-W3", p, "ok", "stile is on PATH, both git shims are current and the guard answers")


def check_dw4(m, p, ctx):
    if "wsl" not in m.placements:
        return None
    wsl = m.placements["wsl"]
    try:
        subs = ctx.registry(LXSS) or {}
    except PermissionError as e:
        return _res("D-W4", p, "unknown", f"the registry could not be read ({e})")
    guid, vals = next(((g, v) for g, v in subs.items()
                       if str(v.get("DistributionName", "")).lower() == wsl.distro.lower()), (None, None))
    if vals is None:
        return _res("D-W4", p, "fail", f"no HKCU Lxss key names the distro {wsl.distro}", "check distro in machine.toml")
    problems = []
    if _wn(str(vals.get("BasePath", ""))) != _wn(ntpath.dirname(wsl.vhdx)):
        problems.append(f"BasePath {vals.get('BasePath')} is not {ntpath.dirname(wsl.vhdx)}")
    if vals.get("Version") != 2:
        problems.append(f"Version is {vals.get('Version')}, not 2")
    if not ctx.exists(wsl.vhdx):
        problems.append(f"{wsl.vhdx} does not exist")
    if problems:
        return _res("D-W4", p, "fail", "; ".join(problems), "wsl --manage <distro> --move, or wsl --set-version",
                    guid=guid)
    return _res("D-W4", p, "ok", f"{wsl.distro} is WSL 2 at {wsl.vhdx}", guid=guid)


def _free_gb(ctx, root: str) -> float | None:
    n = _int(_ps(ctx, _q_free(root)))
    return None if n is None else n / GIB


def check_dw5(m, p, ctx):
    if "wsl" not in m.placements:
        return None
    wsl = m.placements["wsl"]
    disks = [(wsl.vhdx, wsl.disk_gb, "disk_gb")]
    if wsl.work_vhdx:
        disks.append((wsl.work_vhdx, wsl.work_gb, "work_gb"))
    notes, detail, bad = [], {}, []
    for vhdx, want_gb, key in disks:
        name = ntpath.basename(vhdx)
        try:
            size = _int(_ps(ctx, _q_size(vhdx)))
            free = _free_gb(ctx, vhdx)
        except PermissionError as e:
            return _res("D-W5", p, "unknown", f"{name} could not be read ({e})")
        if size is None:
            return _res("D-W5", p, "fail", f"{vhdx} could not be sized")
        gib, need = size / GIB, 0.99 * want_gb
        free_s = "unknown" if free is None else f"{free:.1f}"
        detail[f"{name}_gib"] = gib
        if len(disks) == 1:
            detail.update(vhdx_gib=gib, free_gb=free)
        elif key == "disk_gb":
            detail.update(vhdx_gib=gib, free_gb=free)
        if gib < need:
            bad.append(f"{name} is {gib:.1f} GiB, below {need:.1f} (0.99 x {key} {want_gb}): dynamic or too small")
        else:
            notes.append(f"{name} is {gib:.1f} GiB (fixed); its drive has {free_s} GB free")
    if bad:
        return _res("D-W5", p, "fail", "; ".join(bad), "wsl --shutdown, then recreate it as a fixed disk", **detail)
    return _res("D-W5", p, "ok", "; ".join(notes), **detail)


def check_dw6(m, p, ctx):
    want = m.placements["windows"].defender_exclusions
    if not want:
        return _res("D-W6", p, "ok", "no Defender exclusions are required")
    try:
        out = _ps(ctx, _Q_DEFENDER)
    except PermissionError:
        return _res("D-W6", p, "unknown", "Get-MpPreference needs an elevated shell; doctor never self-elevates",
                    "run stile doctor --only D-W6 from an elevated prompt")
    have = {_wn(x) for x in out.splitlines() if x.strip()}
    missing = [x for x in want if _wn(x) not in have]
    if missing:
        return _res("D-W6", p, "fail", f"Defender does not exclude {', '.join(missing)}",
                    "Add-MpPreference -ExclusionPath <path> (elevated)", missing=missing)
    return _res("D-W6", p, "ok", f"Defender excludes all {len(want)} required path(s)")


def check_dw7(m, p, ctx):
    path = paths_mod.paths_for("windows", ctx.env).wslconfig
    text = _text(ctx, path)
    if text is None:
        return _res("D-W7", p, "fail", f"{path} does not exist", "stile install --user")
    ini, problems = _ini(text), []
    if ini.get("wsl2", {}).get("networkingmode") != "mirrored":
        problems.append("[wsl2] networkingMode is not mirrored")
    if ini.get("experimental", {}).get("automemoryreclaim", "disabled") != "disabled":
        problems.append("[experimental] autoMemoryReclaim is not disabled")
    if ini.get("wsl2", {}).get("sparsevhd", "false") != "false":
        problems.append("[wsl2] sparseVhd is not false")
    if problems:
        return _res("D-W7", p, "fail", "; ".join(problems), "stile install --user, then wsl --shutdown")
    return _res("D-W7", p, "ok", ".wslconfig: mirrored networking, no auto memory reclaim, sparseVhd=false")


def _disks_here(m, p, free_of: Callable[[str], float | None]):
    states, rows = [], []
    for d in m.placements[p].disks:
        free = free_of(d.path)
        if free is None:
            states.append("unknown")
            rows.append(f"{d.name}: free space unreadable")
        elif free < d.block_gb:
            states.append("fail")
            rows.append(f"{d.name} has {free:.1f} GB free, below block {d.block_gb:g}")
        elif free < d.warn_gb:
            states.append("warn")
            rows.append(f"{d.name} has {free:.1f} GB free, below warn {d.warn_gb:g}")
        else:
            rows.append(f"{d.name} {free:.0f} GB free")
    return _worst(states), rows


def check_dw9(m, p, ctx):
    try:
        status, rows = _disks_here(m, p, lambda path: _free_gb(ctx, path))
    except PermissionError as e:
        return _res("D-W9", p, "unknown", f"disk free space could not be read ({e})")
    return _res("D-W9", p, status, "; ".join(rows) or "no disks are watched", None if status == "ok" else "free disk space")


def _hook_cmd(p: Placement, pp, kind: str) -> str:
    return f'"{ntpath.join(pp.bin, "stile.cmd")}" {kind}' if p == "windows" else f"/usr/local/bin/stile {kind}"


def _stile_group(g: dict) -> bool:
    return any("stile" in h.get("command", "") and " hook " in h.get("command", "") for h in g.get("hooks", []))


def _agent_config(m, p, ctx) -> tuple[list[str], list[str]]:
    """The half of D-W10 and D-L10 that is the same on both placements: (problems, unknowns)."""
    pp = paths_mod.paths_for(p, ctx.env)
    j = ntpath.join if p == "windows" else posixpath.join
    d8, problems, unknown = m.digest[:8], [], []
    want = {"PreToolUse": ("Bash|PowerShell" if p == "windows" else "Bash", _hook_cmd(p, pp, "hook pre-tool-use")),
            "SessionStart": (_SESSION_MATCHER, _hook_cmd(p, pp, "hook session-start"))}
    for path in pp.claude_settings:
        text = _text(ctx, path)
        try:
            hooks = json.loads(text)["hooks"] if text else None
        except (ValueError, KeyError, TypeError):
            hooks = None
        if not isinstance(hooks, dict):
            problems.append(f"{path} has no stile hook groups")
            continue
        for event, (matcher, command) in want.items():
            groups = [g for g in hooks.get(event, []) if _stile_group(g)]
            if len(groups) != 1 or groups[0].get("matcher") != matcher or \
                    [h.get("command") for h in groups[0]["hooks"]] != [command]:
                problems.append(f"{path}: the {event} group is missing or not the current command")
    if pp.agy_hooks:
        from .guard import gen_agy
        agy_text = _text(ctx, pp.agy_hooks)
        try:
            agy_doc = json.loads(agy_text) if agy_text else None
        except (ValueError, TypeError):
            agy_doc = None
        if not isinstance(agy_doc, dict) or agy_doc.get(gen_agy.HOOK_NAME) != gen_agy.hook_spec(p, pp):
            problems.append(f"{pp.agy_hooks}: the {gen_agy.HOOK_NAME} hook bundle is missing or not the current command")
    agents = _text(ctx, j(pp.codex_home, "AGENTS.md"))
    found = _DIGEST.search(agents) if agents is not None else None
    if not found or found.group(1) != d8:
        problems.append("Codex AGENTS.md is absent or its digest is stale")
    rules_path = j(pp.codex_home, "rules", "default.rules")
    block = re.search(r"# BEGIN stile \(generated from machine\.toml ([0-9a-f]{8})[^\n]*\n.*?# END stile",
                      _text(ctx, rules_path) or "", re.S)
    if not block or block.group(1) != d8:
        problems.append("the default.rules stile block is absent or stale")
    elif (ctx.guard_status() or {}).get("mode", "block") != "warn":
        codex = shutil.which("codex")  # finds an npm codex.cmd on Windows, which a bare "codex" argv would not
        local = posixpath.join(pp.home, ".local", "bin", "codex") if p == "wsl" else None
        if codex is None and local and os.access(local, os.X_OK):
            codex = local  # a doctor run from the other placement has no login PATH
        if codex is None:
            unknown.append("codex not found, so the default.rules block could not be proven")
        elif "forbidden" not in ctx.run([codex, "execpolicy", "check", "--rules", rules_path, "git", "worktree",
                                         "prune"], 30.0).out.lower():
            problems.append("codex execpolicy check does not answer forbidden for G-PRUNE")
    return problems, unknown


def _claude_env_check(id_: str, p, ctx):
    from . import claudeupdate
    if p == "windows":
        return _res(id_, p, "ok", "not managed yet (#131): no Windows daily update task, so the self-updater stays on")
    pp = paths_mod.paths_for(p, ctx.env)
    problems, seen = claudeupdate.check_settings({path: _text(ctx, path) for path in pp.claude_settings})
    if problems:
        return _res(id_, p, "fail", "; ".join(problems), "stile install --user")
    return _res(id_, p, "ok", f"{claudeupdate.VAR}=1 in {len(seen)} Claude settings file(s)")


def check_dw14(m, p, ctx):
    return _claude_env_check("D-W14", p, ctx)


def check_dl18(m, p, ctx):
    return _claude_env_check("D-L18", p, ctx)


def check_dl19(m, p, ctx):
    from . import claudeupdate
    pp = paths_mod.paths_for(p, ctx.env)
    status, summary = claudeupdate.staleness(_text(ctx, posixpath.join(pp.state, "claude-update.json")), ctx.now())
    return _res("D-L19", p, status, summary, None if status == "ok" else "journalctl --user -u stile-claude-update.service; stile claude update")


def check_dl20(m, p, ctx):
    from . import autoclean
    pp = paths_mod.paths_for(p, ctx.env)
    status, summary = autoclean.staleness(_text(ctx, autoclean.state_path(pp.state)), ctx.now())
    return _res("D-L20", p, status, summary, None if status == "ok" else
                "journalctl --user -u stile-worktree-cleanup.service (docs/worktrees.md)")


def check_dw10(m, p, ctx):
    problems, unknown = _agent_config(m, p, ctx)
    if problems:
        return _res("D-W10", p, "fail", "; ".join(problems), "stile install --user")
    if unknown:
        return _res("D-W10", p, "unknown", "; ".join(unknown), "install codex or put it on PATH")
    return _res("D-W10", p, "ok", "Claude hooks, Antigravity hooks, Codex AGENTS.md and the rules block are current")


def check_dw11(m, p, ctx):
    try:
        out = _ps(ctx, _Q_DISK_GUARD).strip()
    except PermissionError as e:
        return _res("D-W11", p, "unknown", f"scheduled tasks could not be read ({e})")
    if out:
        return _res("D-W11", p, "warn", f"scheduled task \\HerdrDiskGuard still exists ({out})",
                    "schtasks /Delete /TN \\HerdrDiskGuard /F")
    return _res("D-W11", p, "ok", "scheduled task \\HerdrDiskGuard is absent")


# ---- sccache server ------------------------------------------------------------------------------------------

SCCACHE_TIMEOUT_S = 30.0
_SCCACHE_BROKEN = re.compile(r"failed to fill whole buffer|failed to send data to or receive data from server",
                             re.IGNORECASE)


def _sccache_exes(p: Placement, env) -> list[str]:
    if p == "windows":
        return ["sccache"]
    return ["sccache", posixpath.join(env.get("HOME", ""), ".local", "bin", "sccache")]


def sccache_configured(m: Machine, p: Placement, env) -> bool:
    """RUSTC_WRAPPER names sccache in the build env (machine.toml) or in this process's environment."""
    for src in (m.placements[p].build.env, env):
        w = src.get("RUSTC_WRAPPER", "")
        if w and re.split(r"[\\/]", w)[-1].lower().removesuffix(".exe") == "sccache":
            return True
    return False


def sccache_expected_dir(m: Machine, p: Placement) -> str | None:
    """The cache directory this placement's server must report: build.sccache_dir, else SCCACHE_DIR in build.env."""
    b = m.placements[p].build
    return b.sccache_dir or b.env.get("SCCACHE_DIR") or None


def sccache_client_env(m: Machine, p: Placement) -> dict:
    """What a client needs to reach this placement's server (and a started server to use its cache)."""
    b = m.placements[p].build
    env = {"SCCACHE_SERVER_PORT": str(b.sccache_port)}
    if (d := sccache_expected_dir(m, p)):
        env["SCCACHE_DIR"] = d
    if (size := m.placements[p].build.sccache_cap):
        env["SCCACHE_CACHE_SIZE"] = size
    return env


_CACHE_LOC = re.compile(r"^Cache location\s+(.*?)\s*$", re.MULTILINE)


def cache_location(stats: str) -> str | None:
    """The directory of a `Local disk` cache from --show-stats text, or None for another kind of cache (or no line).
    sccache 0.20 prints `Local disk: "H:\\\\x"` with Debug escaping on Windows: doubled backslashes are undone."""
    mt = _CACHE_LOC.search(stats)
    if not mt:
        return None
    val = mt.group(1)
    if not val.lower().startswith("local disk"):
        return None
    val = val.split(":", 1)[1].strip()
    if len(val) >= 2 and val[0] == val[-1] == '"':
        val = val[1:-1].replace("\\\\", "\\")
    return val


_MAX_SIZE = re.compile(r"^Max cache size\s+([0-9.]+)\s*([KMGT])i?B\b", re.MULTILINE)
_UNITS = {"K": 1024, "M": 1024 ** 2, "G": 1024 ** 3, "T": 1024 ** 4}


def cache_cap_bytes(size: str) -> int:
    """The bytes in a machine-file cap such as '10G'."""
    return int(size[:-1]) * _UNITS[size[-1]]


def max_cache_bytes(stats: str) -> float | None:
    """The cap a server reports (`Max cache size  10 GiB`, rounded for display), or None when there is no such line."""
    mt = _MAX_SIZE.search(stats)
    return float(mt.group(1)) * _UNITS[mt.group(2)] if mt else None


def _norm_dir(d: str) -> str:
    return d.replace("\\", "/").rstrip("/").lower() if re.match(r"^[A-Za-z]:", d) else d.rstrip("/")


def _is_windows_path(d: str) -> bool:
    return bool(re.match(r"^[A-Za-z]:[\\/]", d)) or d.startswith("\\\\")


def sccache_probe(m: Machine, p: Placement, run, env, client_env: dict | None = None) -> tuple[str, str, str | None]:
    """(state, detail, exe): state is 'absent' (not installed), 'ok', 'broken', 'wrong-dir' (the server on this
    placement's port caches somewhere else than expected), 'wrong-size' (its cap is not the sccache cache's cap in build.caches) or 'wrong-placement' (that server's cache is a path of the
    other placement: another placement's server owns this port). A server that answers `--show-stats` with the
    communication error, fails it, or does not answer in time is broken."""
    port = (client_env or {}).get("SCCACHE_SERVER_PORT") or m.placements[p].build.sccache_port
    for exe in _sccache_exes(p, env):
        if run([exe, "--version"], 30.0).code != 0:
            continue
        r = run([exe, "--show-stats"], SCCACHE_TIMEOUT_S, env=client_env if client_env is not None else sccache_client_env(m, p))
        text = (r.err + r.out).strip()
        if r.code == -1 and "timed out" in r.err:
            return "broken", f"`sccache --show-stats` timed out after {SCCACHE_TIMEOUT_S:g}s", exe
        if _SCCACHE_BROKEN.search(text):
            return "broken", "the sccache server cannot be reached: " + text.splitlines()[0][:160], exe
        if r.code != 0:
            return "broken", f"`sccache --show-stats` exits {r.code}: " + (text.splitlines() or [""])[0][:160], exe
        loc = cache_location(r.out)
        if loc is None:
            line = _CACHE_LOC.search(r.out)
            raw = line.group(0)[:160] if line else "no `Cache location` line in the --show-stats output"
            return "unreadable", f"cannot tell where the sccache server caches: {raw}", exe
        if loc is not None:
            if _is_windows_path(loc) != (p == "windows"):
                other = "wsl" if p == "windows" else "windows"
                return ("wrong-placement",
                        f"the sccache server on port {port} caches in {loc}, a {other} path: the {other} placement's server owns this port", exe)
            want = sccache_expected_dir(m, p)
            if want and _norm_dir(loc) != _norm_dir(want):
                return "wrong-dir", f"the sccache server on port {port} caches in {loc}, expected {want}", exe
            cap = m.placements[p].build.sccache_cap
            if cap:
                got = max_cache_bytes(r.out)
                if got is None:
                    return "unreadable", f"cannot tell the sccache cache cap: no `Max cache size` line in the --show-stats output (expected {cap})", exe
                if abs(got - cache_cap_bytes(cap)) > 0.01 * cache_cap_bytes(cap):
                    return "wrong-size", f"the sccache server on port {port} has a cache cap of {got / 1024 ** 3:.3g} GiB, expected {cap}", exe
        return "ok", "sccache --show-stats answers", exe
    return "absent", "sccache is not installed", None


def _plain_shell_env(ctx) -> dict:
    """SCCACHE_SERVER_PORT / SCCACHE_DIR as a fresh Windows shell gets them: User scope over Machine scope, else sccache's
    default port 4226. Read from the registry-backed scopes, never from this process's environment."""
    env = {"SCCACHE_SERVER_PORT": "4226"}
    for name in ("SCCACHE_SERVER_PORT", "SCCACHE_DIR"):
        for scope in ("User", "Machine"):
            if (got := _ps(ctx, f"[Environment]::GetEnvironmentVariable('{name}','{scope}')").strip()):
                env[name] = got
                break
    return env


def _sccache_check(id: str, m, p, ctx):
    res = _sccache_probe_check(id, m, p, ctx)
    if res.status != "ok":
        return res
    stuck = _caps_not_enforced(m, p)
    if stuck:
        return _res(id, p, "warn", "; ".join(stuck), "fix the cause named above (a tool missing from the heal unit's PATH: stile install "
                    "--user, then stile heal), or raise the cap in machine.toml build.caches")
    return res


def _caps_not_enforced(m, p) -> list[str]:
    """Declared caches that are over their cap now and whose last heal action (last 24 h) failed or was skipped."""
    import time
    from . import cache_cap, heal
    latest = {a["repo"]: a for a in heal.digest(p, time.time())["problems"] if a.get("kind") == "cache-cap"}
    out = []
    for c in m.placements[p].build.caches:
        a = latest.get(c.name)
        if a is not None and os.path.isdir(c.path) and (size := cache_cap.tree_size(c.path)) > c.cap_bytes:
            out.append(f"cache {c.name} is {size / 1e9:.1f} GB, over its {c.cap} cap, and the last heal could not bring it down: {a['detail']}")
    return out


def _outside_unit(id: str, m, p, ctx):
    """Issue 157: stile-sccache.service is installed but down, so any server now running was started by a client."""
    from . import sccacheunit
    from .units import BUILTIN_OWNER, Unit
    if p != "wsl" or ctx.read_file(sccacheunit.unit_path(ctx.env.get("HOME", ""))) is None:
        return None
    got = _unit_ctl(ctx, Unit(sccacheunit.NAME, BUILTIN_OWNER, "wsl-user", ""), ["is-active", sccacheunit.NAME])
    if got is None or got.strip() in ("active", "activating"):
        return None
    return _res(id, p, "warn", f"{sccacheunit.NAME} is not running ({got.strip() or 'unknown'}), so compiles use a server a client "
                "started in its own cgroup, or none", "stile heal (takes over once no build is running)")


def _sccache_probe_check(id: str, m, p, ctx):
    fix = "stile heal (runs sccache --stop-server, then --start-server)"
    from . import cache_cap
    bad = [f"cache {c.name}: {why}" for c in m.placements[p].build.caches if (why := cache_cap.refusal(m, p, c))]
    if bad:  # heal refuses to evict from these; a person must fix the path in machine.toml
        return _res(id, p, "fail", "; ".join(bad), "fix build.caches in machine.toml: the path must be the tool's own cache folder "
                    "(never home, a repo root or another folder); stile heal evicts nothing from it until then")
    state, detail, _ = sccache_probe(m, p, ctx.run, ctx.env)
    if state == "wrong-placement":
        port = m.placements[p].build.sccache_port
        return _res(id, p, "fail", detail, f"give each placement its own build.sccache_port in machine.toml (this one is {port}), "
                    "stop the other placement's server on it when no build runs there, then stile heal; stile heal never stops it")
    if state in ("broken", "wrong-dir", "wrong-size"):
        return _res(id, p, "fail", detail, fix)
    if state == "unreadable":
        return _res(id, p, "fail", detail, "run `sccache --show-stats` and check its `Cache location` line is `Local disk: <dir>`; "
                    "stile reads that line to prove the server is this placement's")
    if state == "absent":
        if sccache_configured(m, p, ctx.env):
            return _res(id, p, "fail", "RUSTC_WRAPPER is sccache but sccache is not installed", "stile install --user")
        return _res(id, p, "ok", "sccache is not in use here")
    if p == "windows":  # what a fresh shell gets: the persistent User+Machine environment, not this process's
        try:
            plain = _plain_shell_env(ctx)
        except PermissionError as e:
            return _res(id, p, "unknown", f"the persistent environment could not be read ({e})")
        pstate, pdetail, _ = sccache_probe(m, p, ctx.run, ctx.env, client_env=plain)
        if pstate not in ("ok", "absent"):
            return _res(id, p, "fail", f"a plain shell (persistent environment: {', '.join(f'{k}={v}' for k, v in plain.items())}) gets: {pdetail}",
                        "stile install --user (sets the user environment variables), then open a new shell")
    return _outside_unit(id, m, p, ctx) or _res(id, p, "ok", "the sccache server answers --show-stats")


def check_dw12(m, p, ctx):
    return _sccache_check("D-W12", m, p, ctx)


def check_dw13(m, p, ctx):
    """The persistent user environment carries SCCACHE_SERVER_PORT (and SCCACHE_DIR when expected): a plain Windows shell
    has no stile build-env, and without them it dials the default port 4226, which the WSL server owns."""
    want = sccache_client_env(m, p)
    bad = []
    for name, value in want.items():
        try:
            got = _ps(ctx, f"[Environment]::GetEnvironmentVariable('{name}','User')").strip()
        except PermissionError as e:
            return _res("D-W13", p, "unknown", f"the user environment could not be read ({e})")
        if got != value:
            bad.append(f"{name} is {got or 'unset'}, expected {value}")
    if bad:
        return _res("D-W13", p, "fail", "; ".join(bad), "stile install --user (sets them in the user environment), then open a new shell")
    return _res("D-W13", p, "ok", "the user environment sets " + ", ".join(want))


# ---- WSL -----------------------------------------------------------------------------------------------------

def _active(ctx, unit: str) -> bool:
    return ctx.systemctl(["is-active", unit]).strip() == "active"


def check_dl1(m, p, ctx):
    port = m.placements["wsl"].bridge_port
    problems = []
    if not _active(ctx, "stile-bridge.service"):
        problems.append("stile-bridge.service is not active")
    if not ctx.probe("127.0.0.1", port):
        problems.append(f"127.0.0.1:{port} does not accept")
    repo = _first_repo(m, "wsl")
    if repo and not _ls_remote(ctx, m, "wsl", repo.bridge_url(m, "wsl")):
        problems.append(f"git ls-remote {repo.bridge_url(m, 'wsl')} fails")
    if problems:
        return _res("D-L1", p, "fail", "; ".join(problems), "systemctl restart stile-bridge.service")
    return _res("D-L1", p, "ok", f"stile-bridge.service is active and serves 127.0.0.1:{port}")


def check_dl2(m, p, ctx):
    repo = _first_repo(m, "windows")
    if repo is None:
        return _res("D-L2", p, "ok", "no repo is on Windows, so there is nothing to reach")
    url = repo.bridge_url(m, "windows")
    if _ls_remote(ctx, m, "wsl", url):
        return _res("D-L2", p, "ok", f"{url} answers from WSL, so loopback is mirrored")
    return _res("D-L2", p, "fail", f"git ls-remote {url} fails from WSL",
                "check .wslconfig networkingMode=mirrored and \\stile\\bridge")


def check_dl14(m, p, ctx):
    from . import metrics
    return metrics.check_components(m, p, ctx, _res)


def check_dl15(m, p, ctx):
    from . import metrics
    return metrics.check_targets(m, p, ctx, _res)


def check_dl16(m, p, ctx):
    from . import metrics
    return metrics.check_samples(m, p, ctx, _res)


def check_dl17(m, p, ctx):
    from . import metrics
    return metrics.check_store(m, p, ctx, _res)


def check_dl21(m, p, ctx):
    from . import metrics
    return metrics.check_alerts(m, p, ctx, _res)


def check_dl12(m, p, ctx):
    return _sccache_check("D-L12", m, p, ctx)


def _timer_rows(text: str) -> dict[str, dict] | None:
    try:
        rows = json.loads(text)
    except ValueError:
        return None
    if not isinstance(rows, list):
        return None
    return {r.get("unit"): r for r in rows if isinstance(r, dict)}


def _timers(ctx) -> dict[str, dict]:
    return _timer_rows(ctx.systemctl(["list-timers", "--all", "--output=json"]) or "[]") or {}


def _user_timers(ctx, user: str) -> dict[str, dict] | None:
    """The user manager's active timers, or None when its bus cannot be reached. Without --all, systemctl lists only
    timers with a next elapse. A caller with no XDG_RUNTIME_DIR (the W-to-L wsl.exe --exec relay) gets it supplied
    from the uid, since there is no login session to set it."""
    args = ["--user", "list-timers", "--output=json"]
    if ctx.env.get("XDG_RUNTIME_DIR"):
        text = ctx.systemctl(args)
    else:
        uid = ctx.run(["id", "-u"], 15.0).out.strip()
        if not uid.isdigit():
            return None
        text = ctx.run(["env", f"XDG_RUNTIME_DIR=/run/user/{uid}", "systemctl", *args], 30.0).out
    return _timer_rows(text)


def _meminfo_kb(text: str, key: str) -> int:
    mm = re.search(rf"^{re.escape(key)}:\s+(\d+)", text, re.M)
    return int(mm.group(1)) if mm else 0


def check_dl3(m, p, ctx):
    rec = m.placements["wsl"].reclaim
    root = paths_mod.paths_for("wsl", ctx.env).root
    problems, warns = [], []
    if not _active(ctx, "wsl-cache-trim.timer"):
        problems.append("wsl-cache-trim.timer is not active")
    last = (_timers(ctx).get("wsl-cache-trim.timer") or {}).get("last")
    if not isinstance(last, (int, float)) or last <= 0:
        problems.append("wsl-cache-trim.timer has never triggered")
    else:
        age = ctx.now() - last / 1e6
        if age > 2 * rec.interval_s:
            problems.append(f"its last trigger was {age:.0f} s ago, over 2 x interval_s ({2 * rec.interval_s})")
    conf = _text(ctx, posixpath.join(root, "etc/default/wsl-cache-trim")) or ""
    fm = re.search(r"^FLOOR_MB=(\d+)", conf, re.M)
    if not fm or int(fm.group(1)) != rec.floor_mb:
        problems.append(f"/etc/default/wsl-cache-trim FLOOR_MB is {fm.group(1) if fm else 'absent'}, not {rec.floor_mb}")
    mem = _text(ctx, "/proc/meminfo")
    if mem is not None:
        cache_mb = (_meminfo_kb(mem, "Active(file)") + _meminfo_kb(mem, "Inactive(file)")) / 1024
        if cache_mb > rec.floor_mb + 2048:
            warns.append(f"the file cache is {cache_mb:.0f} MB, over floor + 2 GB ({rec.floor_mb + 2048})")
    if problems:
        return _res("D-L3", p, "fail", "; ".join(problems + warns), "stile install --all")
    if warns:
        return _res("D-L3", p, "warn", "; ".join(warns), "check the wsl-cache-trim.service log")
    return _res("D-L3", p, "ok", "wsl-cache-trim runs on time, FLOOR_MB matches and the cache is near the floor")


def check_dl4(m, p, ctx):
    pp = paths_mod.paths_for("wsl", ctx.env)
    problems = []
    shim = _text(ctx, posixpath.join(pp.root, "usr/local/bin/git"))
    if shim is None or "git-guard" not in shim or "exec /usr/bin/git" not in shim:
        problems.append("/usr/local/bin/git is not stile's static shim")
    st = _text(ctx, posixpath.join(pp.root, "usr/local/bin/stile"))
    if st is None or ".local/share/stile/bin/stile" not in st:
        problems.append("/usr/local/bin/stile is not stile's static launcher")
    guard = _text(ctx, posixpath.join(pp.bin, "git-guard"))
    if guard is None or f"machine.toml {m.digest[:8]}" not in guard:
        problems.append("git-guard is absent or carries an old digest")
    found = ctx.run(["sh", "-c", "command -v git"], 15.0).out.strip()
    if found != "/usr/local/bin/git":
        problems.append(f"command -v git is {found or 'empty'}, not /usr/local/bin/git")
    if problems:
        return _res("D-L4", p, "fail", "; ".join(problems), "stile install --all")
    return _res("D-L4", p, "ok", "the static shims and git-guard are current and git resolves to the shim")


def check_dl5(m, p, ctx):
    root = paths_mod.paths_for("wsl", ctx.env).root
    text = _text(ctx, posixpath.join(root, "etc/wsl.conf"))
    ini, problems = _ini(text or ""), []
    if text is None:
        problems.append("/etc/wsl.conf does not exist")
    else:
        if ini.get("boot", {}).get("systemd") != "true":
            problems.append("[boot] systemd is not true")
        if ini.get("interop", {}).get("appendwindowspath") != "false":
            problems.append("[interop] appendWindowsPath is not false")
    state = ctx.systemctl(["is-system-running"]).strip()
    if state not in ("running", "degraded"):
        problems.append(f"systemctl is-system-running says {state or 'nothing'}")
    if problems:
        return _res("D-L5", p, "fail", "; ".join(problems), "stile install --all, then wsl --shutdown")
    return _res("D-L5", p, "ok", f"wsl.conf is right and systemd is {state}")


def check_dl6(m, p, ctx):
    if _active(ctx, "earlyoom.service"):
        return _res("D-L6", p, "ok", "earlyoom.service is active")
    return _res("D-L6", p, "warn", "earlyoom.service is not active", "sudo systemctl enable --now earlyoom")


def check_dl7(m, p, ctx):
    fstype = ctx.run(["findmnt", "-n", "-o", "FSTYPE", "-T", "/tmp"], 15.0).out.strip()
    masked = ctx.systemctl(["is-enabled", "tmp.mount"]).strip() == "masked"
    problems = ([f"/tmp is {fstype}"] if fstype == "tmpfs" else []) + ([] if masked else ["tmp.mount is not masked"])
    if problems:
        return _res("D-L7", p, "warn", "; ".join(problems), "sudo systemctl mask tmp.mount, then wsl --shutdown")
    return _res("D-L7", p, "ok", "/tmp is on disk and tmp.mount is masked")


def check_dl8(m, p, ctx):
    if _active(ctx, "fstrim.timer"):
        return _res("D-L8", p, "ok", "fstrim.timer is active")
    return _res("D-L8", p, "warn", "fstrim.timer is not active", "sudo systemctl enable --now fstrim.timer")


def _df(ctx, path: str) -> tuple[int, int] | None:
    r = ctx.run(["df", "-B1", "--output=size,avail", path], 15.0)
    rows = r.out.strip().splitlines()
    if r.code != 0 or len(rows) < 2:
        return None
    nums = rows[-1].split()
    return (int(nums[0]), int(nums[1])) if len(nums) == 2 and all(n.isdigit() for n in nums) else None


def check_dl9(m, p, ctx):
    wsl = m.placements["wsl"]
    root = _df(ctx, "/")
    if root is None:
        return _res("D-L9", p, "unknown", "df / gave no answer")
    problems = []
    if abs(root[0] / GIB - wsl.disk_gb) > 0.03 * wsl.disk_gb:
        problems.append(f"/ is {root[0] / GIB:.0f} GiB, not within 3% of disk_gb {wsl.disk_gb}")

    def free(path):
        d = _df(ctx, path)
        return None if d is None else d[1] / GIB
    status, rows = _disks_here(m, p, free)
    if problems:
        status = "fail"
    detail = {}
    if wsl.scratch is not None:
        manual = ctx.scratch_manual()
        if manual is None:
            rows.append("scratch size unknown, check `stile scratch`")
        else:
            size, count = manual
            detail.update(scratch_manual_bytes=size, scratch_manual_folders=count)
            if count:
                rows.append(f"{size / GIB:.1f} GiB of scratch awaits manual review, list with `stile scratch`")
    return _res("D-L9", p, status, "; ".join(problems + rows),
                None if status == "ok" else "resize the disk or free space", **detail)


_BTRFS_META = re.compile(r"^Metadata,\w+: Size:(\d+), Used:(\d+)", re.MULTILINE)
_BTRFS_UNALLOC = re.compile(r"^\s*Device unallocated:\s+(\d+)", re.MULTILINE)
_BTRFS_RESERVE = re.compile(r"^\s*Global reserve:\s+(\d+)\s+\(used: (\d+)\)", re.MULTILINE)
# btrfs adds metadata chunks on demand from unallocated device space, so "metadata is 95% full" alone is normal. A
# metadata chunk is at most 1 GiB and DUP metadata allocates two copies, so metadata can grow while at least
# 2 GiB is unallocated. Below that, growth depends on the room left inside the chunks that exist.
METADATA_CHUNK_PAIR_GIB = 2.0
METADATA_SLACK_GIB = 1.0  # room inside the allocated metadata chunks that still lets work continue without growth


def btrfs_metadata_verdict(usage: str, mount: str) -> tuple[str, str, dict] | None:
    """Judge `btrfs filesystem usage -b` output: (status, summary, detail) or None when it cannot be read.
    fail: the global reserve is in use (the filesystem is already out of metadata), or metadata cannot grow (under one
    DUP chunk pair unallocated) and its chunks are nearly full. warn: unallocated space is under one chunk pair."""
    un, meta, res = _BTRFS_UNALLOC.search(usage), _BTRFS_META.search(usage), _BTRFS_RESERVE.search(usage)
    if not (un and meta):
        return None
    unalloc, total, used = int(un.group(1)), int(meta.group(1)), int(meta.group(2))
    slack = (total - used) / GIB
    detail = {"unallocated": unalloc, "metadata_total": total, "metadata_used": used}
    state = f"metadata {100 * used / total:.0f}% of {total / GIB:.1f} GiB used, {unalloc / GIB:.1f} GiB unallocated"
    if res and int(res.group(2)) > 0:
        return "fail", f"btrfs global reserve on {mount} is in use ({state})", detail
    if unalloc / GIB < METADATA_CHUNK_PAIR_GIB:
        status = "fail" if slack < METADATA_SLACK_GIB else "warn"
        return status, f"btrfs on {mount} cannot grow metadata: {state}, {slack:.2f} GiB free in its chunks", detail
    return "ok", state, detail


def check_dl13(m, p, ctx):
    """The work volume (repos_root's own disk) is mounted where machine.toml says, with the declared file system and
    size, and btrfs still has metadata room (running out of it gives ENOSPC while df shows free space)."""
    wsl = m.placements["wsl"]
    if not wsl.work_vhdx:
        return None
    mount, fstype = wsl.work_mount, wsl.work_fstype
    r = ctx.run(["findmnt", "-n", "-o", "FSTYPE,TARGET,LABEL", "-T", mount], 15.0)
    cols = r.out.split()
    fix = "stile heal (re-attaches and mounts it), or stile install --all then wsl --shutdown"
    if r.code != 0 or len(cols) < 2:
        return _res("D-L13", p, "unknown", f"findmnt gave no answer for {mount}")
    got_type, target, label = cols[0], cols[1], cols[2] if len(cols) > 2 else ""
    problems = []
    if target != mount:
        problems.append(f"{mount} is not a mount point (it is on {target}): the work disk is not mounted")
    elif got_type != fstype:
        problems.append(f"{mount} is {got_type}, not {fstype}")
    elif label and label != wsl.work_label:
        problems.append(f"{mount} has label {label}, not {wsl.work_label}")
    d = _df(ctx, mount)
    if not problems and d is not None and abs(d[0] / GIB - wsl.work_gb) > 0.03 * wsl.work_gb:
        problems.append(f"{mount} is {d[0] / GIB:.0f} GiB, not within 3% of work_gb {wsl.work_gb}")
    if problems:
        return _res("D-L13", p, "fail", "; ".join(problems), fix)
    note = f"{mount} is {fstype} ({label or 'no label'}), {d[0] / GIB:.0f} GiB" if d else f"{mount} is {fstype}"
    if fstype == "btrfs":
        usage = ctx.run(["btrfs", "filesystem", "usage", "-b", mount], 15.0)
        verdict = btrfs_metadata_verdict(usage.out, mount) if usage.out else None
        if verdict is None:
            return _res("D-L13", p, "unknown", f"btrfs filesystem usage -b {mount} gave output stile cannot read "
                        "(unallocated space and metadata size not found)")
        if verdict:
            status, summary, detail = verdict
            if status != "ok":
                return _res("D-L13", p, status, summary,
                            "free space: delete or move data off the work disk, or grow work.vhdx and btrfs "
                            "filesystem resize max (balance cannot help when nothing is unallocated)", **detail)
            note += f"; {summary}"
    return _res("D-L13", p, "ok", note)


def check_dl10(m, p, ctx):
    problems, unknown = _agent_config(m, p, ctx)
    pp = paths_mod.paths_for("wsl", ctx.env)
    cfg = _text(ctx, posixpath.join(pp.codex_home, "config.toml"))
    roots: list = []
    if cfg is None:
        problems.append("~/.codex/config.toml does not exist")
    else:
        def walk(node):
            if isinstance(node, dict):
                for k, v in node.items():
                    if k == "workspace_roots":
                        # a list (workspace_roots = [...]) or Codex's permission-profile table ("path" = true)
                        roots.extend(v if isinstance(v, list) else [k2 for k2, on in v.items() if on]
                                     if isinstance(v, dict) else [v])
                    else:
                        walk(v)
        try:
            parsed = tomllib.loads(cfg)
            walk(parsed)
            mnt = [k for k in (parsed.get("projects") or {}) if str(k).startswith("/mnt/")]
            if mnt:
                problems.append(f"config.toml still trusts {', '.join(mnt)}")
        except tomllib.TOMLDecodeError:
            problems.append("~/.codex/config.toml is not valid TOML")
        want = [m.placements["wsl"].repos_root]
        if sorted(map(str, roots)) != want:
            problems.append(f"Codex workspace roots are {roots}, not exactly {want}")
        if "Herdr development folder defaults" in cfg:
            problems.append("the old Herdr workspace block is still in config.toml")
    if problems:
        return _res("D-L10", p, "fail", "; ".join(problems), "stile install --user", roots=roots)
    if unknown:
        return _res("D-L10", p, "unknown", "; ".join(unknown), "install codex or put it on PATH", roots=roots)
    return _res("D-L10", p, "ok", "Claude hooks, Antigravity hooks, Codex files and workspace roots are current", roots=roots)


def check_dl11(m, p, ctx):
    """Linger: without it the systemd user manager, and every declared wsl-user unit, stops when the last session ends.
    Required only when some enabled user unit is declared; which units those are is the declared list's business."""
    from . import agentscope, autoclean, claudeupdate, install, units
    user = m.placements["wsl"].user
    try:
        mine = [u for u in install.declared_units(m, p, paths_mod.paths_for("wsl", ctx.env), "user")
                if u.enabled and u.name not in (agentscope.TIMER, claudeupdate.TIMER, autoclean.TIMER)]  # no linger need: the re-adopt timer matters only while herdr runs, and the Persistent update and cleanup timers catch up at the next login
    except units.UnitError as e:
        return _res("D-L11", p, "unknown", f"the declared units could not be read ({e})")
    if not mine:
        return _res("D-L11", p, "ok", "no enabled user unit is declared, so linger is not needed")
    linger = ctx.run(["loginctl", "show-user", user, "--property=Linger"], 15.0).out.strip()
    names = ", ".join(u.name for u in mine)
    if linger != "Linger=yes":
        return _res("D-L11", p, "warn", f"linger is not yes, so the user units stop with the last session ({names})",
                    f"loginctl enable-linger {user}")
    return _res("D-L11", p, "ok", f"linger is yes for the declared user units ({names})")


# ---- the declared units (ADR 0008) --------------------------------------------------------------------------

def _unit_ctl(ctx, u, args: list[str]) -> str | None:
    """`systemctl <args>` for the unit's manager, or None when the user manager's bus cannot be reached. A caller with no
    XDG_RUNTIME_DIR (the W-to-L wsl.exe --exec relay) gets it supplied from the uid."""
    if u.placement != "wsl-user":
        return ctx.systemctl(args)
    if ctx.env.get("XDG_RUNTIME_DIR"):
        return ctx.systemctl(["--user", *args])
    uid = ctx.run(["id", "-u"], 15.0).out.strip()
    if not uid.isdigit():
        return None
    return ctx.run(["env", f"XDG_RUNTIME_DIR=/run/user/{uid}", "systemctl", "--user", *args], 30.0).out


def _unit_fix(u) -> str:
    return {"wsl-user": "stile install --user", "wsl-system": "stile install --system",
            "windows-task": "stile install --placement windows"}[u.placement]


def _task_query(name: str) -> str:
    path, leaf = ntpath.split(name)
    return (f"$t = Get-ScheduledTask -TaskPath '{path}\\' -TaskName '{leaf}' -ErrorAction SilentlyContinue; "
            "if ($t) { $i = $t | Get-ScheduledTaskInfo; "
            "\"$($t.State)|$($i.LastTaskResult)|$($i.LastRunTime.ToString('o'))\" }")


def _task_status(ctx, u) -> tuple[str, str, dict]:
    """(status, problem, detail) for a registered task: it exists, is not disabled, and its last run did not fail."""
    from . import units
    try:
        raw = _ps(ctx, _task_query(u.name)).strip()
    except PermissionError as e:
        return "unknown", f"task {u.name} could not be read without elevation ({e})", {}
    if not raw:
        return "fail", f"task {u.name} is not registered", {"registered": False}
    state, _, rest = raw.partition("|")
    code_s, _, when = rest.partition("|")
    code = _int(code_s)
    detail = {"registered": True, "state": state, "last_run": when or None,
              "last_result": None if code is None else code & 0xFFFFFFFF}
    if state == "Disabled":
        return "fail", f"task {u.name} is disabled", detail
    if code is None:
        return "unknown", f"task {u.name} gave no last result ({raw!r})", detail
    if not units.task_result_ok(code):
        return "fail", (f"task {u.name} last ran at {when or 'an unknown time'} and failed with {units.task_result_text(code)}"), detail
    return "ok", "", detail


def _changed_since_start(ctx, u, path: str) -> str | None:
    """Why a running user service is on an old unit file (its file is newer than its ActiveEnterTimestamp), or None when it
    is not, or when either time cannot be read."""
    shown = _unit_ctl(ctx, u, ["show", u.name, "-p", "ActiveEnterTimestamp", "--timestamp=unix"]) or ""
    started = re.search(r"ActiveEnterTimestamp=@(\d+)", shown)
    got = ctx.run(["stat", "-c", "%Y", path], 15.0)
    mtime = got.out.strip()
    if not started or got.code != 0 or not mtime.isdigit() or int(mtime) <= int(started.group(1)):
        return None
    return f"the file is {int(mtime) - int(started.group(1))} s newer than the running process"


def _unit_result(m, p, ctx, paths, u) -> "CheckResult":
    from . import install, units
    who = f"{u.name} ({u.owner})"
    detail = {"unit": u.name, "owner": u.owner, "placement": u.placement, "probe": u.how}
    problems: list[str] = []
    outs = install.unit_outs(u, paths)
    missing = [o.path for o in outs if ctx.read_file(o.path) is None]
    stale = [o.path for o in outs if o.path not in missing and ctx.read_file(o.path) != o.data]
    detail.update(present=not missing, current=not missing and not stale)
    if missing:
        problems.append(f"{missing[0]} is missing")
    elif stale:
        problems.append(f"{stale[0]} differs from its template")
    status = "fail" if problems else "ok"
    if u.is_task:
        tstatus, why, extra = _task_status(ctx, u)
        detail.update(extra)
        if why:
            problems.append(why)
        if tstatus == "fail":
            status = "fail"
        elif tstatus == "unknown" and status == "ok":
            status = "unknown"
    elif u.how in ("enabled", "active") and not missing:
        en = _unit_ctl(ctx, u, ["is-enabled", u.name])
        ac = _unit_ctl(ctx, u, ["is-active", u.name]) if en is not None else None
        if en is None:
            return _res("D-U1", p, "unknown", f"{who}: the systemd user manager could not be reached (no user bus)",
                        "run stile doctor from a WSL shell", **detail)
        detail.update(enabled=en.strip() in ("enabled", "enabled-runtime"), active=(ac or "").strip() in ("active", "activating"))
        if not detail["enabled"]:
            problems.append(f"{u.name} is not enabled ({en.strip() or 'unknown'})")
        elif u.how == "active" and not detail["active"]:
            problems.append(f"{u.name} is not active ({(ac or '').strip() or 'unknown'})")
        if problems:
            status = "fail"
        elif detail["active"] and u.name.endswith(".service"):
            since = _changed_since_start(ctx, u, outs[0].path)
            if since:
                detail["changed_since_start"] = True
                return _res("D-U1", p, "warn", f"{who}: unit changed since start ({since})", _unit_fix(u), **detail)
    if problems:
        return _res("D-U1", p, status, f"{who}: " + "; ".join(problems), _unit_fix(u), **detail)
    bits = ["present", "current"] + (["enabled", "active"] if u.how == "active" else ["enabled"] if u.how == "enabled" else [])
    if u.is_task:
        bits.append(f"last result {units.task_result_text(detail['last_result'])}" if detail.get("last_result") is not None else "registered")
    return _res("D-U1", p, "ok", f"{who}: " + ", ".join(bits), **detail)


def check_du1(m, p, ctx):
    """Every declared unit (stile's own and the entries other tools contributed) with its owner: present, current, enabled,
    active, and for a scheduled task its registration and last run result."""
    from . import install, units
    paths = paths_mod.paths_for(p, ctx.env)
    try:
        declared, problems = install.declared_state(m, p, paths)
    except units.UnitError as e:
        return _res("D-U1", p, "fail", f"the unit declarations are unusable: {e}", "fix or delete the named file")
    bad = [_res("D-U1", p, "fail", f"the unit declarations are unusable: {why}", "fix or delete the named file; nothing is retired meanwhile")
           for why in problems]
    return bad + [_unit_result(m, p, ctx, paths, u) for u in declared] or _res("D-U1", p, "ok", "no unit is declared here")


# ---- one powershell.exe per doctor run ------------------------------------------------------------------------
# Starting powershell.exe costs 0.5 to 8 s on a loaded Windows host and the checks used to start one per query, serially
# (46 s in all). The queries each Windows check will make are known up front, so PsBatch runs them in ONE process the
# first time any check asks, and answers every later ctx.powershell(cmd) from that cache. The checks are unchanged: they
# still call _ps(ctx, cmd) and get the same stdout, or PermissionError, a separate process would have given them.

PS_QUERY_MS = 25000  # one query's deadline inside the batch; past it the row is marked timed out and reruns alone

_PS_BATCH = (
    "$q=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('@@B64@@'))|ConvertFrom-Json;"
    # a fresh runspace per query: no variables, $Error or $ErrorActionPreference carry from one query to the next
    "$jobs=@(foreach($c in $q){$rs=[runspacefactory]::CreateRunspace();$rs.Open();$ps=[powershell]::Create();"
    "$ps.Runspace=$rs;[void]$ps.AddScript($c);[pscustomobject]@{ps=$ps;rs=$rs;h=$ps.BeginInvoke()}});"
    "$sw=[Diagnostics.Stopwatch]::StartNew();"
    "$res=@(foreach($j in $jobs){$o=@();$e=@();$bad=$false;$to=$false;"
    "$left=[Math]::Max(1,@@MS@@-$sw.ElapsedMilliseconds);"
    "if($j.h.AsyncWaitHandle.WaitOne([int]$left)){"
    "try{$o=@($j.ps.EndInvoke($j.h))}catch{$e+=''+$_;$bad=$true};"
    "$e+=@($j.ps.Streams.Error|ForEach-Object{''+$_});if($j.ps.HadErrors){$bad=$true}"
    "}else{$to=$true;try{$j.ps.Stop()}catch{}};"
    "$j.rs.Dispose();"
    "[pscustomobject]@{out=(($o|Out-String));err=($e -join [string][char]10);failed=$bad;timeout=$to}});"
    "[Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes((ConvertTo-Json -InputObject $res -Compress)))")


def ps_batch_script(cmds: list[str]) -> str:
    """The one PowerShell script that runs every cmd in its own runspace (the queries wait on WMI, so they overlap) and prints base64(UTF-8 JSON [{out, err}, ...])."""
    import base64
    return _PS_BATCH.replace("@@MS@@", str(PS_QUERY_MS)).replace(
        "@@B64@@", base64.b64encode(json.dumps(cmds).encode("utf-8")).decode("ascii"))


def parse_ps_batch(cmds: list[str], stdout: str) -> dict[str, tuple[str, str]] | None:
    """{cmd: (stdout, stderr, failed)} from the script's output; None when it did not answer one entry per command. A row
    that timed out is left out, so the caller reruns just that query."""
    import base64
    try:
        rows = json.loads(base64.b64decode(stdout.strip(), validate=True).decode("utf-8"))
    except ValueError:
        return None
    if isinstance(rows, dict):
        rows = [rows]
    if not isinstance(rows, list) or len(rows) != len(cmds):
        return None
    return {c: (str(r.get("out") or ""), str(r.get("err") or ""), bool(r.get("failed")))
            for c, r in zip(cmds, rows) if not r.get("timeout")}


def windows_queries(m: Machine, p: Placement, env, only: set[str] | None = None) -> list[str]:
    """Every PowerShell query the selected Windows checks will make, in order, without repeats."""
    if p != "windows":
        return []
    use = lambda id: only is None or id in only  # noqa: E731
    qs: list[str] = []
    if use("D-W1"):
        qs += [_Q_BRIDGE_STATE, _Q_DAEMON_CMDLINE]
    if use("D-W3"):
        qs.append(_Q_USER_PATH)
    if use("D-W5") and "wsl" in m.placements:
        wsl = m.placements["wsl"]
        for vhdx in [wsl.vhdx] + ([wsl.work_vhdx] if wsl.work_vhdx else []):
            qs += [_q_size(vhdx), _q_free(vhdx)]
    if use("D-W6") and m.placements["windows"].defender_exclusions:
        qs.append(_Q_DEFENDER)
    if use("D-W9"):
        qs += [_q_free(d.path) for d in m.placements[p].disks]
    if use("D-W11"):
        qs.append(_Q_DISK_GUARD)
    if use("D-U1"):
        from . import install
        try:
            declared, _ = install.declared_state(m, p, paths_mod.paths_for(p, env))
            qs += [_task_query(u.name) for u in declared if u.is_task]
        except Exception:  # noqa: BLE001 - the check reports it; these queries fall back to one process each
            pass
    return list(dict.fromkeys(qs))


class PsBatch:
    """ctx.powershell for the real Windows doctor: `fetch(cmds)` runs them in one process and returns {cmd: (out, err, failed)}
    (or None); a cmd outside the batch, one that timed out there, or all of them when the batch was lost, runs alone through
    `single`. `misses` lists those reruns."""

    def __init__(self, wanted: Callable[[], list[str]], fetch: Callable[[list[str]], dict | None],
                 single: Callable[[str], str]) -> None:
        self._wanted, self._fetch, self._single = wanted, fetch, single
        self._cache: dict | None = None
        self._thread = None
        self.misses: list[str] = []

    def _load(self) -> None:
        cmds = self._wanted()
        self._cache = (self._fetch(cmds) if cmds else None) or {}

    def start(self) -> None:
        """Run the batch on a thread now; the first query waits for it."""
        import threading
        if self._thread is None and self._cache is None:
            self._thread = threading.Thread(target=self._load, daemon=True)
            self._thread.start()

    def __call__(self, cmd: str) -> str:
        if self._thread is not None:
            self._thread.join()
        if self._cache is None:
            self._load()
        hit = self._cache.get(cmd)
        if hit is None:
            self.misses.append(cmd)
            return self._single(cmd)
        out, err, failed = hit
        if failed and re.search(r"administrator|access (is )?denied", err, re.I):  # as the per-process path: failed only
            raise PermissionError(err.strip()[:200])
        return out


CHECKS = [
    ("D-W1", "windows", check_dw1), ("D-W2", "windows", check_dw2), ("D-W3", "windows", check_dw3),
    ("D-W4", "windows", check_dw4), ("D-W5", "windows", check_dw5), ("D-W6", "windows", check_dw6),
    ("D-W7", "windows", check_dw7), ("D-W9", "windows", check_dw9),
    ("D-W10", "windows", check_dw10), ("D-W11", "windows", check_dw11), ("D-W12", "windows", check_dw12), ("D-W13", "windows", check_dw13), ("D-W14", "windows", check_dw14),
    ("D-U1", "windows", check_du1),
    ("D-L1", "wsl", check_dl1), ("D-L2", "wsl", check_dl2), ("D-L3", "wsl", check_dl3), ("D-L4", "wsl", check_dl4),
    ("D-L5", "wsl", check_dl5), ("D-L6", "wsl", check_dl6), ("D-L7", "wsl", check_dl7), ("D-L8", "wsl", check_dl8),
    ("D-L9", "wsl", check_dl9), ("D-L10", "wsl", check_dl10), ("D-L11", "wsl", check_dl11),
    ("D-L12", "wsl", check_dl12), ("D-L13", "wsl", check_dl13), ("D-L14", "wsl", check_dl14), ("D-L15", "wsl", check_dl15),
    ("D-L16", "wsl", check_dl16), ("D-L17", "wsl", check_dl17), ("D-L18", "wsl", check_dl18), ("D-L19", "wsl", check_dl19), ("D-L20", "wsl", check_dl20), ("D-L21", "wsl", check_dl21), ("D-U1", "wsl", check_du1),
]
