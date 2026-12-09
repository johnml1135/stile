# stile run

```
stile run --placement windows [--cwd DIR] [--timeout S] [--json] -- <command> [args...]
```

Runs the command on the other placement and returns its exit code, stdout and stderr. It needs no herdr, no bridge and no
scheduled task. stile's own Windows calls (follow-main's fast-forward of the Windows clone) use the same function,
`stile.run.run_on`.

## Mechanism (WSL to Windows)

WSL interop lets a Linux process exec a Windows `.exe` directly. `stile run` execs the machine's Windows python (the
placement's `python` path, seen as `/mnt/<drive>/...`) with a short `-c` stub. The stub starts the command with an argv
list and returns its exit code. Output goes straight through the inherited stdout and stderr (with `--json` it is
captured into the `stdout` and `stderr` fields).

I looked at the alternatives and kept this one:

- The bridge and the `stile-bridge` / `stile-heal` scheduled tasks serve git and heal; they are not a command channel, and
  a scheduled task cannot return an exit code or output without extra plumbing.
- `cmd.exe /c` and `powershell.exe -Command` re-parse every argument (`&`, `%`, quotes), so quoting would need per-shell
  escaping.
- herdr-x needs the Windows herdr running, which is what failed after a reboot.

## Quoting and cwd

- Quoting: each argument is one element of an argv list. WSL interop quotes the list for Windows `CreateProcess`, the stub
  passes it to `subprocess.run` as a list, and no shell sees it. Spaces, quotes, `&` and `%` arrive unchanged. To use a
  shell, name it: `-- cmd /c "echo hi & exit 3"`.
- cwd: pass a Windows drive path (`--cwd 'H:\repos'` or `H:/repos`). WSL starts the Windows process in `/mnt/h/repos`
  (the drive path as WSL sees it) and the stub also uses it as the command's cwd, so a directory on a Windows drive works
  with no UNC warning. With no `--cwd` the command starts in `C:\`.
- Programs are found with the Windows PATH (`git` finds `git.exe`). A missing program exits 127 and says so on stderr.
- `--timeout S` kills the command and exits 124.

## Failures

If interop is disabled (`/proc/sys/fs/binfmt_misc/WSLInterop` is missing, or the exec fails), stile exits 5 (Unreachable)
with:

> WSL interop is off or the Windows side is not reachable. Set `[interop] enabled=true` in /etc/wsl.conf, run
> `wsl.exe --shutdown` from Windows, reopen WSL, and check that /mnt/c is mounted

## Windows to WSL

`stile run --placement wsl --cwd /home/you -- ls` from Windows runs `wsl.exe -d <distro> --cd DIR --exec <argv>`; the
argv is passed to Linux with no shell.
