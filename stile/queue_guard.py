"""What an agent of the queue may not do (docs/queue.md, "Guardrails"). Active from the first start, in two places:

* `gh` and `git` wrappers first on the agent's PATH (`install`), which see the real argv however the command was written;
* a PreToolUse hook (`hook`) that parses the command line, for a program called by its full path.

`gh` is an allow list: reads, and for an implementer or fixer `pr create|edit|ready`. In the entry's clone, or towards its origin, `git push`
only to the entry's own branch, never for a reviewer, and no remote or config writes; other repositories are free. It guards against mistakes, not against a hostile program running as the owner."""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence

from . import spawn
from .guard.decide import Call
from .guard.rules import norm0, simple_commands

ENV_ROLE, ENV_BRANCH, ENV_MAIN = "STILE_QUEUE_ROLE", "STILE_QUEUE_BRANCH", "STILE_QUEUE_MAIN"
ENV_PR = "STILE_QUEUE_PR"  # the entry's pull request, when it had one at the start
ENV_CLONE = "STILE_QUEUE_CLONE"  # the common git directory of the entry's clone
ENV_ORIGIN = "STILE_QUEUE_ORIGIN"  # the URLs of the entry's origin, one a line
WRAPPED = ("gh", "git")
_GH_READS = {"pr": {"view", "list", "diff", "checks", "status", "checkout"}, "issue": {"view", "list", "status"},
             "run": {"view", "list", "watch"}, "repo": {"view"}, "label": {"list"}, "workflow": {"view", "list"},
             "release": {"view", "list"}, "auth": {"status"}}
_GH_WRITES = {"pr": {"create", "edit", "ready"}}
_PUSH_FLAGS = {"-u", "--set-upstream", "-f", "--force", "--force-with-lease", "--force-if-includes", "-q", "--quiet", "-v",
               "--verbose", "--porcelain", "--progress"}
_GIT_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--attr-source", "--shallow-file",
              "--super-prefix"}
# options of `git config` whose next word is a value, not the key
_CONFIG_FILE = ("-f", "--file")
_CONFIG_VALUE = {*_CONFIG_FILE, "--blob", "--type", "--default", "--comment", "--value", "--url"}
# subcommands that can neither push nor write remotes or config: the wrapper passes them on without starting Python
_GIT_PLAIN = ("status diff log show add commit checkout switch restore branch fetch pull merge rebase rev-parse rev-list "
              "ls-files ls-tree cat-file grep blame describe tag reset rm mv init clone worktree merge-base for-each-ref "
              "show-ref symbolic-ref hash-object update-index cherry-pick revert clean shortlog reflog ls-remote "
              "check-ignore check-ref-format diff-tree diff-index write-tree read-tree commit-tree update-ref stash "
              "version").split()
_GH_PLAIN = ("pr view", "pr list", "pr diff", "pr checks", "pr status", "issue view", "issue list", "issue status",
             "run view", "run list", "run watch", "repo view", "auth status")
# short options of `gh pr create|edit|ready` that take a value
_GH_VALUE = set("aBbFHlmprtTR")
_GH_LONG_VALUE = {"--assignee", "--base", "--body", "--body-file", "--head", "--label", "--milestone", "--project",
                  "--reviewer", "--title", "--template", "--repo", "--recover", "--add-assignee", "--add-label",
                  "--add-project", "--add-reviewer", "--remove-assignee", "--remove-label", "--remove-project",
                  "--remove-reviewer"}
_REMOTE_WRITES = "add set-url remove rm rename set-branches set-head".split()
_CONFIG_WRITES = {"--add", "--unset", "--unset-all", "--replace-all", "--remove-section", "--rename-section", "-e",
                  "--edit", "set", "unset", "remove-section", "rename-section", "edit"}
_CONFIG_KEYS = re.compile(r"^(remote|url|push|alias|include|includeif)\.|^core\.hookspath$|"
                          r"^branch\..*\.(remote|pushremote|merge)$", re.IGNORECASE)


def _options(args: Sequence[str], *names: str) -> list[str]:
    """The values given to any of these options, in the `-x v`, `-xv`, `--long v` and `--long=v` forms."""
    out = []
    for i, a in enumerate(args):
        for n in names:
            if a == n and i + 1 < len(args):
                out.append(args[i + 1])
            elif n.startswith("--") and a.startswith(n + "="):
                out.append(a[len(n) + 1:])
            elif len(n) == 2 and a.startswith(n) and len(a) > 2:
                out.append(a[2:].removeprefix("="))
    return out


def _gh_args(args: Sequence[str]) -> tuple[list[tuple[str, str | None]], list[str]]:
    """(the options with their values, the other words) as gh reads them, `-fd` and `-dBmain` included."""
    flags: list[tuple[str, str | None]] = []
    words: list[str] = []
    it = iter(args)
    for a in it:
        if a.startswith("--"):
            name, eq, value = a.partition("=")
            flags.append((name, value if eq else next(it, "") if name in _GH_LONG_VALUE else None))
        elif a.startswith("-") and len(a) > 1:
            for i in range(1, len(a)):
                if a[i] in _GH_VALUE:
                    flags.append(("-" + a[i], a[i + 1:].removeprefix("=") or next(it, "")))
                    break
                flags.append(("-" + a[i], None))
        else:
            words.append(a)
    return flags, words


def _gh_write(sub: str, rest: Sequence[str], branch: str, main: str, pr: str) -> str:
    flags, words = _gh_args(rest)

    def given(*names: str) -> list[str]:
        return [v or "" for n, v in flags if n in names]

    if any(b != main for b in given("-B", "--base")):
        return f"a pull request against another base than {main}"
    if sub == "create":
        if any(n in ("-d", "--draft") and v != "false" for n, v in flags):
            return "a draft pull request"
        if any(h.rpartition(":")[2] != branch for h in given("-H", "--head")):
            return f"a pull request from another branch than {branch}"
    elif any(w != branch and not (pr and w == pr) for w in words):
        return f"`gh pr {sub}` of another pull request; name your branch {branch}, or nothing"
    return ""


def _gh(args: Sequence[str], role: str, branch: str, main: str, pr: str = "") -> str:
    words, i = [], 0
    while i < len(args):
        if args[i] in ("-R", "--repo", "--hostname"):
            i += 2
            continue
        if not args[i].startswith("-"):
            words.append(args[i])
        if words[:1] == ["api"] or len(words) == 2:
            break
        i += 1
    if not words or words[0] in ("help", "version", "search"):
        return ""
    group, sub = words[0], words[1] if len(words) > 1 else ""
    rest = list(args[i + 1:])
    if group == "api":
        fields = _options(rest, "-f", "-F", "--field", "--raw-field")
        method = (_options(rest, "-X", "--method") or ["POST" if fields or _options(rest, "--input") else "GET"])[-1]
        if "graphql" in rest:
            unseen = _options(rest, "--input") or any(f.startswith("query=@") for f in fields)
            return "a GraphQL mutation, or a query this check cannot read" \
                if unseen or any(re.search(r"\bmutation\b", f, re.IGNORECASE) for f in fields) else ""
        return "" if method.upper() == "GET" else f"`gh api` with method {method.upper()}"
    if sub in _GH_READS.get(group, ()) or (not sub and group in _GH_READS):
        return ""
    if role != "reviewer" and sub in _GH_WRITES.get(group, ()):
        return _gh_write(sub, rest, branch, main, pr)
    return f"`gh {group} {sub}`".replace(" `", "`")


def _split(args: Sequence[str]) -> tuple[list[str], str, list[str]]:
    """(git's own options, the subcommand or "", its arguments)."""
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in _GIT_VALUE else 1
    return list(args[:i]), args[i] if i < len(args) else "", list(args[i + 1:])


def _config_write(rest: Sequence[str]) -> str:
    """The remote, url, push or alias key a `git config` writes, or ""."""
    words = [a for a, before in zip(rest, ["", *rest]) if not a.startswith("-") and a not in _CONFIG_WRITES
             and before not in _CONFIG_VALUE]
    if any(a in ("--get", "--get-all", "--get-regexp", "--list", "-l", "get", "list") for a in rest):
        return ""
    edits = [a for a in rest if a in _CONFIG_WRITES]
    if not edits and len(words) < 2:
        return ""
    if any(a in ("-e", "--edit", "edit") for a in edits):
        return "the file"
    if any("section" in a for a in edits):
        return next((w for w in words if w.split(".")[0].lower() in ("remote", "url", "push", "alias")), "")
    return words[0] if words and _CONFIG_KEYS.search(words[0]) else ""


def _git(args: Sequence[str], role: str, branch: str, alias: Callable[[str], str],
         scoped: Callable[[Sequence[str]], bool]) -> str:
    own, sub, rest = _split(args)
    if not sub:
        return ""
    why = ""
    if any(a == "-c" and b.lower().startswith("alias.") for a, b in zip(own, own[1:])):
        why = "a git alias on the command line"
    elif sub in ("send-pack", "http-push"):
        why = f"`git {sub}`"
    elif sub == "push":
        why = _push(rest, role, branch)
    elif sub == "remote":
        verb = next((a for a in rest if not a.startswith("-")), "")
        if verb in _REMOTE_WRITES:
            why = f"`git remote {verb}` in the queue's clone"
    elif sub == "config":
        if key := _config_write(rest):
            why = f"`git config` writing {key} in the queue's clone"
    else:
        value = alias(sub)
        if value.startswith("!") or "push" in value:
            why = f"the git alias {sub!r}, which can push"
    return why if why and scoped(args) else ""


def _push(rest: Sequence[str], role: str, branch: str) -> str:
    if role == "reviewer":
        return "a reviewer only reads: `git push`"
    how = f"push only your branch: `git push -u origin {branch}`"
    if bad := next((a for a in rest if a.startswith("-") and a.split("=")[0] not in _PUSH_FLAGS), None):
        return f"`git push {bad}`; {how}"
    positional = [a for a in rest if not a.startswith("-")]
    if len(positional) < 2 or positional[0] != "origin":
        return f"`git push` without naming origin and the branch; {how}"
    for spec in positional[1:]:
        source, colon, target = spec.removeprefix("+").partition(":")
        if (colon and not source) or (target if colon else source).removeprefix("refs/heads/") != branch or not branch:
            return f"`git push` to {spec!r}; {how}"
    return ""


def _stile(args: Sequence[str]) -> str:
    words = [a for a in args if not a.startswith("-")]
    group, sub = (words + ["", ""])[:2]
    if group == "queue" and not (sub in ("status", "show") or (sub == "step" and "--dry-run" in args)):
        return f"`stile queue {sub}`"
    if group == "lead" and sub != "list":
        return f"`stile lead {sub}`"
    return "`stile land`" if group == "land" else ""


def refusal(argv: Sequence[str], role: str, branch: str, main: str, alias: Callable[[str], str] = lambda _: "",
            scoped: Callable[[Sequence[str]], bool] = lambda _: True, pr: str = "") -> str:
    """Why an agent of the queue may not run this command (program first), or "". `scoped(git arguments)` says whether
    the git command touches the entry's clone or origin; elsewhere git is free."""
    if not argv:
        return ""
    name, args = norm0(argv[0]), [str(a) for a in argv[1:]]
    if name.startswith("python") and "-m" in args and args[args.index("-m") + 1:][:1] == ["stile"]:
        name, args = "stile", args[args.index("-m") + 2:]
    if name == "gh":
        return _gh(args, role, branch, main, pr)
    if name == "git":
        return _git(args, role, branch, alias, scoped)
    return _stile(args) if name == "stile" else ""


def _facts(env: Mapping[str, str]) -> tuple[str, str, str]:
    """(role, branch, main); without them the strictest: a reviewer with no branch."""
    return env.get(ENV_ROLE) or "reviewer", env.get(ENV_BRANCH, ""), env.get(ENV_MAIN) or "main"


def _url(url: str, folder: str) -> str:
    """One name for the ways to write a repository: GitHub's URL forms, or a path on this machine."""
    if found := re.search(r"github\.com(?::\d+)?[:/]+([^/]+/[^/]+?)(?:\.git)?/?$", url, re.IGNORECASE):
        return "github:" + found.group(1).lower()
    path = os.path.join(folder, url.removeprefix("file://"))
    return os.path.realpath(path) if os.path.exists(path) else url.rstrip("/")


def _folder(cwd: str, own: Sequence[str]) -> str:
    """Where git runs, after its `-C` options."""
    for a, b in zip(own, own[1:]):
        if a == "-C":
            cwd = os.path.join(cwd, b)
    return cwd


def _within(path: str, folder: str) -> bool:
    return os.path.realpath(path).startswith(os.path.realpath(folder) + os.sep)


def _push_instead(url: str, rewrites: Sequence[str]) -> list[str]:
    """What `git push <url>` goes to by `url.<base>.pushInsteadOf`, which `ls-remote --get-url` does not apply; []
    when no rule matches. `rewrites` are the `key value` lines of the config."""
    found = []
    for line in rewrites:
        key, _, prefix = line.partition(" ")
        if prefix and url.startswith(prefix):
            found.append((len(prefix), key[len("url."):-len(".pushinsteadof")] + url[len(prefix):]))
    return [max(found)[1]] if found else []


def in_entry(git: str, args: Sequence[str], env: Mapping[str, str], cwd: str | None) -> bool:
    """Whether the git command runs in the entry's clone or its worktrees, or pushes to the entry's origin. True when
    that cannot be told."""
    clone = env.get(ENV_CLONE)
    if not clone or cwd is None:
        return True
    own, sub, rest = _split(args)

    def ask(*query: str) -> list[str]:
        got = subprocess.run([git, *own, *query], cwd=cwd, env=dict(env), capture_output=True, text=True, check=False,
                             stdin=subprocess.DEVNULL, **spawn.kw())
        return got.stdout.split("\n")[:-1] if got.returncode == 0 else []

    try:
        if sub == "config" and any(_within(os.path.join(_folder(cwd, own), f), clone)
                                   for f in _options(rest, *_CONFIG_FILE)):
            return True
        common = ask("rev-parse", "--path-format=absolute", "--git-common-dir")
        if not common or os.path.realpath(common[0]) == os.path.realpath(clone):
            return True
        if sub not in ("push", "send-pack", "http-push"):
            return False
        folder = _folder(cwd, own)
        targets = [a.removeprefix("--repo=") for a in rest if not a.startswith("-") or a.startswith("--repo=")]
        if not targets:
            branch = (ask("rev-parse", "--abbrev-ref", "HEAD") or [""])[0]
            for key in (f"branch.{branch}.pushRemote", "remote.pushDefault", f"branch.{branch}.remote"):
                if targets := ask("config", "--get", key):
                    break
            targets = targets or ["origin"]
        origins = {_url(u, folder) for u in env.get(ENV_ORIGIN, "").split("\n") if u}
        rewrites = ask("config", "--get-regexp", r"^url\..*\.pushinsteadof$")
        urls = [u for t in targets for u in ask("remote", "get-url", "--push", "--all", t)
                or ask("ls-remote", "--get-url", t) + _push_instead(t, rewrites)]
        return any(_url(u, folder) in origins for u in urls)
    except OSError:
        return True


def message(why: str) -> str:
    return f"stile queue: an agent of the queue may not do this: {why}. Say so in your report if the task needs it."


def check_command(command: str, env: Mapping[str, str], cwd: str | None = None) -> str:
    """The refusal message for a shell command line run in `cwd`, or ""."""
    call = Call(enforcer="claude", placement="wsl", argv=None, command=command, cwd=cwd, env=env, session=None)
    git = shutil.which("git", path=env.get("PATH")) or "git"
    found = simple_commands(call)
    texts = [command] if found is None else list(found.raw)
    for text in texts:
        if re.search(r"\b(gh|push|stile)\b", text):
            return message("a command line that cannot be parsed and names gh, push or stile")
    for s in found or ():
        if why := refusal(s.argv, *_facts(env), scoped=lambda args, where=s.cwd: in_entry(git, args, env, where),
                          pr=env.get(ENV_PR, "")):
            return message(why)
    return ""


def _fast_path(name: str, real: str) -> str:
    """The sh lines that pass a harmless call straight on: Python costs more than git itself."""
    if name == "gh":
        cases = "|".join(f"'{c}'" for c in _GH_PLAIN)
        return f'case "$1 $2" in {cases}) exec {real} "$@" ;; esac\n'
    return ('sub=; skip=\nfor a in "$@"; do\n'
            '  if [ -n "$skip" ]; then skip=; case $a in [Aa][Ll][Ii][Aa][Ss].*) sub=alias; break ;; esac; continue; fi\n'
            f'  case $a in {"|".join(sorted(_GIT_VALUE))}) skip=1 ;; -*) ;; *) sub=$a; break ;; esac\n'
            'done\n'
            f'case $sub in \'\'|{"|".join(_GIT_PLAIN)}) exec {real} "$@" ;; esac\n')


def install(folder: str, root: str) -> str:
    """Write the wrappers into `folder`; `root` holds the stile package. The PATH entry to put first."""
    os.makedirs(folder, mode=0o700, exist_ok=True)
    search = os.pathsep.join(p for p in os.environ.get("PATH", "").split(os.pathsep) if p and p != folder)
    for name in WRAPPED:
        real = shutil.which(name, path=search)
        if not real:
            continue
        code = f"import sys; sys.path.insert(0, {root!r}); from stile.queue_guard import main; sys.exit(main(sys.argv[1:]))"
        path = os.path.join(folder, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(f"#!/bin/sh\n{_fast_path(name, shlex.quote(real))}"
                    f"exec {shlex.join([sys.executable, '-c', code, 'exec', real])} \"$@\"\n")
        os.chmod(path, 0o700)
    return folder


def hook_settings(root: str) -> str:
    """`claude --settings` JSON that runs this module's hook on every Bash call."""
    code = f"import sys; sys.path.insert(0, {root!r}); from stile.queue_guard import main; sys.exit(main(['hook']))"
    return json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
        {"type": "command", "command": shlex.join([sys.executable, "-c", code]), "timeout": 20}]}]}})


def deny(reason: str) -> str:
    return json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                              "permissionDecisionReason": reason}})


def main(argv: Sequence[str]) -> int:
    if argv[:1] == ["hook"]:
        try:
            data = json.loads(sys.stdin.read())
            why = check_command(data["tool_input"]["command"], os.environ, data.get("cwd"))
        except Exception as e:  # noqa: BLE001 - a guardrail that cannot read the call refuses it
            why = message(f"the guardrail could not read the command ({type(e).__name__})")
        if why:
            print(deny(why))
        return 0
    real, args = argv[1], list(argv[2:])

    def alias(name: str) -> str:
        got = subprocess.run([real, *_split(args)[0], "config", "--get", f"alias.{name}"], capture_output=True, text=True,
                             check=False, **spawn.kw())
        return got.stdout.strip()

    if why := refusal([real, *args], *_facts(os.environ), alias=alias, pr=os.environ.get(ENV_PR, ""),
                      scoped=lambda a: in_entry(real, a, os.environ, os.getcwd())):
        print(message(why), file=sys.stderr)
        return 1
    os.execv(real, [real, *args])
