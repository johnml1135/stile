# 0006. No compatibility shims and no migrations

Status: accepted

## Context
stile is a tool one machine owner installs from one clone and re-runs after pulling. Aliases, deprecation periods and
data migrations keep dead behaviour alive and hide which path really runs. The project history shows the pattern
instead: the old extensionless `git` and `stile` sh launchers were replaced by native `.exe` launchers, and install
deletes the old files (`stile/install.py` `remove_stale`).

## Decision
- When behaviour changes, the old behaviour is removed in the same change. No alias, deprecated option, fallback or
  compatibility layer is kept.
- No data migrations. State files are rewritten by the new code; a re-install or `stile heal` is the upgrade.
- Cleaning up what an earlier version installed is allowed: it removes stale files, only when they carry stile's marker.
- Failure is loud. An unreadable fact fails closed (ADR 0002) and a failed producer is alerted (ADR 0003); stile does
  not fall back to a quieter, wrong answer.

## Consequences
- Docs and tests describe one behaviour only.
- Removing a surface may break a caller; the change says what replaces it.
- Anyone who pins an old command line must update when they pull.
