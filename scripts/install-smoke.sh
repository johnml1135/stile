#!/usr/bin/env bash
# Install smoke test for CI: installs stile into a throwaway HOME, runs the installed `stile --version` from inside a
# checkout (it must name a commit, never "dev"), and `stile doctor` against examples/machine.example.toml (it must run
# and return a structured result; the example machine need not pass).
# It does not run the system step (it needs wsl.exe) and does not exercise follow_main unit rendering.
# install.sh's last step reaches into the real system through wsl.exe, so this refuses to run outside CI.
set -euo pipefail
[ "${CI:-}" = true ] && [ "${GITHUB_ACTIONS:-}" = true ] && [ -n "${RUNNER_TEMP:-}" ] || { echo "install-smoke: runs only in GitHub Actions (CI, GITHUB_ACTIONS=true and RUNNER_TEMP set); install.sh would touch this machine's system files" >&2; exit 2; }
# A real WSL machine has WSL_DISTRO_NAME; a runner does not. The script sets it below, so it must not be set already.
[ -z "${WSL_DISTRO_NAME:-}" ] || { echo "install-smoke: WSL_DISTRO_NAME is set, so this looks like a real WSL machine" >&2; exit 2; }
if command -v wsl.exe >/dev/null 2>&1 || [ -x /mnt/c/Windows/System32/wsl.exe ]; then
  echo "install-smoke: wsl.exe is reachable; install.sh would run the system step as root on this machine" >&2; exit 2
fi
repo=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
export HOME; HOME=$(mktemp -d)
# stile only runs on WSL or Windows (placement.detect); a CI runner is neither, so present it as the WSL placement. The
# wsl.exe guard above has already shown nothing here can reach a real Windows host.
export WSL_DISTRO_NAME=ci-smoke
log=$(mktemp)
# The example machine turns follow_main on, which makes the user part enable a systemd unit for it; a CI runner has no
# user systemd instance, so smoke-test with a copy of the example that has no follow_main line.
machine=$HOME/machine.toml
grep -v '^follow_main' "$repo/examples/machine.example.toml" >"$machine"
# The metrics stack downloads about 150 MB of pinned binaries; a smoke test skips them (its units are written but not
# enabled while a binary is absent). It also could not enable them: the runner's user manager reads the real home, not this one.
export STILE_SKIP_ONLINE=1
# A CI runner has no wsl.exe, so install.sh ends with its wsl.exe error after the user part; anything else is a failure.
if ! "$repo/install.sh" --machine "$machine" >"$log" 2>&1; then
  grep -q 'wsl.exe not found' "$log" || { cat "$log"; echo "install-smoke: install.sh failed" >&2; exit 1; }
fi
stile="$HOME/.local/share/stile/bin/stile"
cd "$repo"
version=$("$stile" --version)
echo "$version"
case "$version" in "stile dev"|"") echo "install-smoke: version is '$version'" >&2; exit 1 ;; esac
"$stile" doctor --json >"$HOME/doctor.json" || true   # the example machine may fail checks; only the shape matters
python3 - "$HOME/doctor.json" <<'PY'
import json, sys
result = json.load(open(sys.argv[1]))
assert isinstance(result, dict) and "ok" in result, result
print("doctor returned a structured result, ok =", result["ok"])
PY
