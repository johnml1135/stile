# 0007. One declared list of machine units drives install, doctor and heal

Status: accepted

## Context
Background units reached the machine through more than one installer, and nothing answered which units should exist
and which do. Adding a timer meant editing the unit file, an installer, doctor, heal, the profile template and a
golden. A timer interval change did not take effect because the general setup did not install the other tool's
units, and that installer printed "(disabled)" for a timer that stayed enabled. doctor named one other tool's timer
by hand, and heal found that tool's audit script by a fixed path.

## Decision
- One list of units. Each entry has a **name**, an **owner**, a **placement**, an **enabled** default, a **template**
  and a **probe**. `stile install`, `stile doctor` and `stile heal` read the same list (`stile/units.py`; the
  built-in entries are in `stile/install.py` `builtin_units`).
- Placements: `wsl-user` (a systemd `--user` unit in `~/.config/systemd/user`), `wsl-system` (a root-owned unit in
  `/etc/systemd/system`, installed by `stile install --system`) and `windows-task` (a Task Scheduler task whose
  definition is the template, an XML file; the name is the task path, such as `\stile\heal`).
- `enabled` says whether install enables and starts the unit (default true). A unit that is not enabled by default
  (a service a timer starts, a template unit) is written and must exist and match, nothing more.
- `probe` says what doctor and heal expect of a live unit: `present` (the file exists and matches the template),
  `enabled` (also enabled), `active` (also active) or `task` (a Windows task: registered, enabled, and its last run
  did not fail). The default is `active` for an enabled systemd unit, `present` for any other and `task` for a task.
- Other tools contribute entries as `*.toml` files in the drop-in folder `units.d` next to the machine file
  (`~/.config/stile/units.d`, `%APPDATA%\stile\units.d`). A file holds `[[unit]]` tables:

  ```toml
  [[unit]]
  name = "example-cleanup.timer"      # a unit file name, or a task path on windows
  owner = "example-tool"              # who contributed it; shown by doctor and heal
  placement = "wsl-user"              # wsl-user | wsl-system | windows-task
  enabled = true                      # optional, default true
  template = "example-cleanup.timer"  # a file beside this toml
  probe = "active"                    # optional, see above
  ```

  The template may use `@@STILE@@` (the stile launcher), `@@HOME@@`, `@@USER@@`, `@@STATE@@`, `@@BIN@@` and `@@APP@@`;
  any other `@@name@@` is an error. A timer and the service it starts are two entries. An entry for the other
  placement is ignored. A bad file is an error that names the file and the key; stile never skips it quietly.
  `owner = "stile"` and a name that two entries declare are refused.
- stile keeps a manifest of the units it installed (`<state>/units.json`, `<root>/etc/stile/units.json`). A unit that
  is in the manifest and no longer on the list is disabled and deleted by the next install or heal. Removing a unit is
  deleting its entry; no negative test and no cleanup code are needed.
- Install writes a changed file, runs `daemon-reload`, enables the unit and restarts a timer whose file changed, so a
  new schedule takes effect. Heal repairs the same drift for user units and tasks; a system unit needs
  `stile install --system` and heal says so.
- Doctor `D-U1` reports every declared unit with its owner: present, current, enabled, active, and for a task the
  last run result. Nothing in stile names another tool's unit.
- The other couplings to a lane runner are configuration, not code: the machine file's `[lanes]` table names the
  environment variable a lane jail exports and the marker files that keep a worktree, and `audit_script` names a
  deployment audit that heal runs. See `examples/machine.example.toml`.

## Consequences
- Adding or removing a unit is one entry. A tool that wants a timer on this machine drops a file; it does not
  patch stile.
- A contributed template is trusted like any file the owner puts in their config folder: install runs systemctl
  and schtasks for it as the user (or root for `wsl-system`). stile does not sandbox it.
- Companion files (a script a unit runs) are not part of an entry; the contributing tool installs them. Only stile's
  own `wsl-cache-trim` carries one, through the built-in list.
- A machine that had a unit installed by hand has it adopted the first time install writes the same name.
