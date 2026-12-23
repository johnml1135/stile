#!/usr/bin/env bash
# Installs stile on the WSL placement: a versioned copy of the package under ~/.local/share/stile/app, the launcher in
# ~/.local/share/stile/bin, your machine file at ~/.config/stile/machine.toml, then `stile install` for this placement
# (user part, then the system part as root through wsl.exe, which needs no sudo password).
#
#   ./install.sh --machine /path/to/machine.toml     # first install: your machine file (see examples/machine.example.toml)
#   ./install.sh                                     # later: keeps the installed machine file
#
# STILE_MACHINE_FILE names the machine file too. Put ~/.local/share/stile/bin on PATH. Run install.ps1 for the Windows
# placement. Needs Python 3.13 or later (stile checks it) and git.
set -euo pipefail

repo=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
machine_src="${STILE_MACHINE_FILE:-}"
while [ $# -gt 0 ]; do
  case "$1" in
    --machine) machine_src="${2:?--machine needs a path}"; shift 2 ;;
    -h|--help) sed -n '2,10p' "${BASH_SOURCE[0]}"; exit 0 ;;
    *) echo "install.sh: unknown argument $1" >&2; exit 2 ;;
  esac
done

share="$HOME/.local/share/stile"; app="$share/app"
conf="$HOME/.config/stile/machine.toml"
if [ -n "$machine_src" ]; then
  [ -f "$machine_src" ] || { echo "install.sh: machine file $machine_src does not exist" >&2; exit 2; }
elif [ ! -f "$conf" ]; then
  echo "install.sh: no machine file. Copy examples/machine.example.toml, edit it, and run: ./install.sh --machine <file>" >&2
  exit 2
fi

if git -C "$repo" rev-parse --short HEAD >/dev/null 2>&1; then
  sha=$(git -C "$repo" rev-parse --short HEAD)
  # autocrlf: a Windows checkout read from WSL has CRLF files that are not changes (Windows git sets autocrlf)
  if ! git -C "$repo" diff --ignore-cr-at-eol --quiet HEAD -- stile bin 2>/dev/null \
     || [ -n "$(git -C "$repo" ls-files --others --exclude-standard -- stile bin)" ]; then sha="$sha-dirty"; fi
else
  sha="local"
fi
copy="$app/$sha"
# The hook's filter belongs to the old code: without it every call runs the guard, until L4 writes the new one.
rm -f "$share/bin/guard-filter.awk"
mkdir -p "$copy/stile" "$copy/bin" "$copy/skills" "$share/bin"                       # L1: the package, the launchers install reads, the skills it links
if command -v rsync >/dev/null 2>&1; then
  rsync -a --delete --exclude __pycache__ "$repo/stile/" "$copy/stile/"
  rsync -a --delete "$repo/bin/" "$copy/bin/"
  rsync -a --delete "$repo/skills/" "$copy/skills/"
else
  rm -rf "$copy/stile" "$copy/bin" "$copy/skills" && mkdir -p "$copy/stile" "$copy/bin" "$copy/skills"
  cp -a "$repo/stile/." "$copy/stile/" && find "$copy/stile" -name __pycache__ -prune -exec rm -rf {} +
  cp -a "$repo/bin/." "$copy/bin/"
  cp -a "$repo/skills/." "$copy/skills/"
fi
sed -i "s/^__version__ = .*/__version__ = \"$sha\"/" "$copy/stile/__init__.py"
touch "$copy"
ln -sfn "$copy" "$app/current"
# keep the last 3 app copies (the new one sorts first)
{ ls -1t "$app" | grep -vx current | tail -n +4 || true; } | while IFS= read -r old; do rm -rf "${app:?}/$old"; echo "removed $app/$old"; done
install -D -m 0755 "$repo/bin/stile" "$share/bin/stile"                              # L2: the repo's launcher, byte for byte
if [ -n "$machine_src" ]; then install -D -m 0644 "$machine_src" "$conf"; fi         # L3
"$share/bin/stile" install --placement wsl --user --json                             # L4
# L5: root through wsl.exe -u root needs no sudo password
wsl_exe=$(command -v wsl.exe || true)
[ -n "$wsl_exe" ] || [ ! -x /mnt/c/Windows/System32/wsl.exe ] || wsl_exe=/mnt/c/Windows/System32/wsl.exe
if [ -z "$wsl_exe" ]; then
  echo "install.sh: wsl.exe not found; run this from WSL with Windows interop enabled (see [interop] in /etc/wsl.conf)" >&2
  exit 1
fi
distro_args=()
if [ -n "${WSL_DISTRO_NAME:-}" ]; then distro_args=(-d "$WSL_DISTRO_NAME"); fi
"$wsl_exe" ${distro_args[@]+"${distro_args[@]}"} -u root --exec "$HOME/.local/share/stile/bin/stile" install --placement wsl --system --json
echo "stile $sha installed"
