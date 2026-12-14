# stile pane guard (ADR 0012): source this from ~/.bashrc, near the top. Written by `stile install --user` to
# ~/.local/share/stile/bin/pane-guard.sh:
#
#     [ -f "$HOME/.local/share/stile/bin/pane-guard.sh" ] && . "$HOME/.local/share/stile/bin/pane-guard.sh"
#
# In a herdr pane (HERDR_PANE_ID set) whose shell is not already in a pane scope, the shell re-executes itself inside
# `pane-<id>-<pid>.scope` under stile-agents.slice, so the pane and everything it starts count as interactive work and
# get per-pane CPU numbers. Everything else is a no-op: another shell, a non-interactive one, a pane already scoped, a
# second source, a machine with no systemd user manager. It never leaves the pane without a shell: the real call is made
# only after the same call has worked once on a throwaway command, and any failure falls through to the plain shell.
# The scope gets the same KillMode=none and OOMPolicy=continue as an adopted pane's, so stopping it kills nothing.
# STILE_PANE_GUARD=0 turns it off for one shell. STILE_CGROUP_FILE exists for the tests.
case $- in
  *i*)
    if [ -n "${HERDR_PANE_ID:-}" ] && [ -z "${STILE_PANE_SCOPED:-}" ] && [ "${STILE_PANE_GUARD:-1}" != 0 ]; then
      _stile_cg=$(sed -n 's/^0:://p' "${STILE_CGROUP_FILE:-/proc/self/cgroup}" 2>/dev/null)
      case "$_stile_cg" in
        */pane-*.scope|*/pane-*.scope/*) export STILE_PANE_SCOPED=1 ;;  # already in a pane scope (a second source, or the re-exec)
        *)
          if command -v systemd-run >/dev/null 2>&1; then
            _stile_id=$(printf '%s' "$HERDR_PANE_ID" | tr -c 'A-Za-z0-9_.-' '-')
            export STILE_PANE_SCOPED=1  # also stops the re-executed shell from trying again
            if systemd-run --user --scope --quiet --collect --slice=stile-agents.slice \
                 --unit="pane-${_stile_id}-$$-probe" true >/dev/null 2>&1; then
              exec systemd-run --user --scope --quiet --collect --slice=stile-agents.slice \
                   -p KillMode=none -p OOMPolicy=continue --unit="pane-${_stile_id}-$$" "${BASH:-bash}" -l
            fi
            unset STILE_PANE_SCOPED  # the probe failed or the exec did: carry on in the plain shell
          fi ;;
      esac
      unset _stile_cg _stile_id
    fi ;;
esac
