"""The priority-class slices (ADR 0012): where agents and builds live inside the systemd user manager.

Four slices, no CPU quotas, only weights (CPUWeight orders siblings and caps nothing):

  stile-agents.slice      herdr and every agent pane: interactive work. CPUWeight 1000, MemoryLow 6G (about a fifth of
                          this machine's 31 GiB). MemoryLow protects only as far as every ancestor also carries a
                          memory.low, and `user.slice` and `user@<uid>.service` carry none by default, so today it is
                          the declared intent and the doctor row reports the effective value; it needs a system-level
                          drop-in (root) on user.slice to bite.
  stile-urgent.slice      work that must not wait. CPUWeight 1000.
  stile-normal.slice      the default class. CPUWeight 100.
  stile-background.slice  seed builds, follow-main, cache trim, scans, loops. CPUWeight=idle. It must be set on the
                          SLICE: idle on a scope whose parent slice has weight 100 still competes as an equal (spike
                          2026-12-14: normal scopes took 98 s of CPU against 2.5 s once the slice was idle).

They are declared as wsl-user units (install.builtin_units) so `stile install --user` writes them and doctor D-U1 checks
the files; D-S1 here checks the live settings. A slice has no start step: systemd creates it when its first scope runs.
"""
from __future__ import annotations

from dataclasses import dataclass

from .units import BUILTIN_OWNER, Unit


@dataclass(frozen=True, slots=True)
class SliceSpec:
    name: str
    cpu_weight: str  # a number or "idle", exactly as systemctl prints it
    memory_low: str | None  # as written in the unit; None = not set
    why: str
    memory_high: str | None = None  # a throttle (reclaim pressure), never a kill and never a CPU cap; "75%" is of physical RAM

    @property
    def text(self) -> str:
        lines = ["# managed by stile (ADR 0012)", "[Unit]", f"Description={self.why}", "", "[Slice]",
                 f"CPUWeight={self.cpu_weight}"]
        if self.memory_low:
            lines.append(f"MemoryLow={self.memory_low}")
        if self.memory_high:
            lines.append(f"MemoryHigh={self.memory_high}")
        return "\n".join(lines) + "\n"


SLICES = (
    SliceSpec("stile-agents.slice", "1000", "6G", "stile agents: herdr and every agent pane (interactive)"),
    SliceSpec("stile-urgent.slice", "1000", None, "stile urgent class"),
    SliceSpec("stile-normal.slice", "100", None, "stile normal class"),
    SliceSpec("stile-background.slice", "idle", None, "stile background class (idle weight, set on the slice)",
              memory_high="75%"),
)
BY_NAME = {s.name: s for s in SLICES}
AGENTS_SLICE = "stile-agents.slice"
GIB = 2 ** 30


def units() -> list[Unit]:
    """The slice files, as declared units: enabled=False gives the probe `present`, so install writes them and does no
    enable or start (a slice cannot be enabled)."""
    return [Unit(s.name, BUILTIN_OWNER, "wsl-user", s.text, enabled=False) for s in SLICES]


def memory_low_bytes(text: str | None) -> int | None:
    if not text:
        return None
    mult = {"K": 2 ** 10, "M": 2 ** 20, "G": 2 ** 30, "T": 2 ** 40}.get(text[-1])
    return int(text[:-1]) * mult if mult else int(text)


def _show(ctx, name: str) -> dict[str, str] | None:
    from .doctor_hosts import _unit_ctl
    probe = Unit(name, BUILTIN_OWNER, "wsl-user", "")
    out = _unit_ctl(ctx, probe, ["show", name, "-p", "CPUWeight", "-p", "MemoryLow", "-p", "LoadState"])
    if out is None:
        return None
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)


def check_ds1(m, p, ctx):
    """D-S1: every priority slice exists in the user manager with the declared CPUWeight (and MemoryLow where declared).
    The live value, not the file: a slice edited on disk but never reloaded, or a runtime `set-property`, shows here."""
    from .doctor import _res
    rows = []
    for spec in SLICES:
        got = _show(ctx, spec.name)
        if got is None:
            return _res("D-S1", p, "unknown", "the systemd user manager could not be reached (no user bus)",
                        "run stile doctor from a WSL shell")
        problems = []
        if got.get("LoadState") not in ("loaded",):
            problems.append(f"{spec.name} is not loaded ({got.get('LoadState', 'unknown')})")
        else:
            if got.get("CPUWeight") != spec.cpu_weight:
                problems.append(f"{spec.name} CPUWeight is {got.get('CPUWeight')}, want {spec.cpu_weight}")
            want = memory_low_bytes(spec.memory_low)
            if want is not None and str(want) != got.get("MemoryLow"):
                problems.append(f"{spec.name} MemoryLow is {got.get('MemoryLow')}, want {want}")
        rows.append((spec, problems))
    bad = [x for _, ps in rows for x in ps]
    if bad:
        return _res("D-S1", p, "fail", "; ".join(bad), "stile install --user, then systemctl --user daemon-reload",
                    slices={s.name: not ps for s, ps in rows})
    return _res("D-S1", p, "ok", "slices loaded with the declared weights: "
                + ", ".join(f"{s.name} {s.cpu_weight}" for s, _ in rows), slices={s.name: True for s, _ in rows})


CHECKS = [("D-S1", "wsl", check_ds1)]
