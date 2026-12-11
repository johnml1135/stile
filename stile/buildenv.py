"""stile build-env: the build environment for a placement (spec 4.4.11)."""
from __future__ import annotations

import argparse
import shlex

from . import cli
from .machine import Machine, Placement


def build_env(m: Machine, p: Placement) -> dict:
    facts = m.placements[p].build
    wrap: list[str] = []
    if facts.nice is not None:
        wrap += ["nice", "-n", str(facts.nice)]
    if facts.ionice_class is not None:
        wrap += ["ionice", "-c", str(facts.ionice_class)]
    env = {**facts.env, "MAX_BUILD_JOBS": str(facts.max_build_jobs), "SCCACHE_SERVER_PORT": str(facts.sccache_port)}
    if facts.sccache_dir:
        env["SCCACHE_DIR"] = facts.sccache_dir
    if facts.sccache_cache_size:
        env["SCCACHE_CACHE_SIZE"] = facts.sccache_cache_size
    return {"env": env, "wrap": wrap, "max_build_jobs": facts.max_build_jobs}


def _quote(value: str) -> str:
    return "'" + value.replace("'", "'\\''") + "'"


def shell_lines(result: dict) -> str:
    lines = [f"export {k}={_quote(v)}\n" for k, v in result["env"].items()]
    lines.append(f"alias build-wrap={_quote(shlex.join(result['wrap']))}\n")  # '' on W: a plain pass-through
    return "".join(lines)


def _args(sub: argparse.ArgumentParser) -> None:
    group = sub.add_mutually_exclusive_group()
    group.add_argument("--shell", action="store_true", help="print export lines and the build-wrap alias")


def cmd_build_env(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    result = build_env(m, p)
    if args.shell:
        return {**result, "text": shell_lines(result)}
    return result


cli.register("build-env", _args, cmd_build_env, read_only=True)
