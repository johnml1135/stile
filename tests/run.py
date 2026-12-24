#!/usr/bin/env python3
"""Run the stile test modules concurrently: run.py [-j N] [--changed | module ...].

On Linux every temporary file goes under /dev/shm: the runner waits while memory is short, then stops, and never falls
back to the disk. Without a usable /dev/shm it fails at once. Tests that need a real disk are listed in tests.fixtures.DISK_TESTS."""
import argparse
import ast
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import nullcontext
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import warnings

ROOT = Path(__file__).resolve().parent.parent
HOME_VARS = ('HOME', 'USERPROFILE', 'LOCALAPPDATA', 'APPDATA',
             'XDG_CONFIG_HOME', 'XDG_STATE_HOME', 'XDG_DATA_HOME')
RAM_DIR = '/dev/shm'
# they read every module of stile/, which no import or file name shows
TREE_SCANS = {'test_single_owner', 'test_spawn', 'test_windows_import'}
NEED_AVAILABLE = 2 * 1024 ** 3  # MemAvailable before a module starts
NEED_SHM_FREE = 1024 ** 3
MEMORY_WAIT_S = 600


def short_of_memory():
    """Why a module may not start now, or None."""
    try:
        with open('/proc/meminfo') as f:
            available = next(int(line.split()[1]) * 1024 for line in f if line.startswith('MemAvailable:'))
        free = shutil.disk_usage(RAM_DIR).free
    except (OSError, StopIteration) as e:
        return f'cannot read memory or {RAM_DIR}: {e}'
    if available < NEED_AVAILABLE or free < NEED_SHM_FREE:
        return (f'memory is short: {available >> 20} MiB available (need {NEED_AVAILABLE >> 20}), '
                f'{free >> 20} MiB free in {RAM_DIR} (need {NEED_SHM_FREE >> 20})')
    return None


def wait_for_memory(short=short_of_memory, wait_s=MEMORY_WAIT_S, sleep=time.sleep):
    """Wait until there is memory for another module; after wait_s return the reason there still is not."""
    end = time.monotonic() + wait_s
    why = short()
    if why:
        print(f'waiting up to {wait_s}s: {why}', file=sys.stderr, flush=True)
    while why and time.monotonic() < end:
        sleep(5)
        why = short()
    return why


def start_time(pid):
    """The kernel's start stamp of a running process, or None; with the pid it names one process."""
    try:
        with open(f'/proc/{pid}/stat') as f:
            return f.read().rsplit(')', 1)[1].split()[19]
    except OSError:
        return None


def sweep(ram_dir):
    """Remove the run folders of runners that are gone (killed before they could clean up)."""
    for entry in os.scandir(ram_dir):
        owner = re.match(r'stile-test-(\d+)-(\d+)-', entry.name)
        if owner and entry.is_dir(follow_symlinks=False) and start_time(owner[1]) != owner[2]:
            shutil.rmtree(entry.path, ignore_errors=True)


def unusable_ram_dir():
    """Why temporary files cannot go to RAM_DIR on this machine at all, or None."""
    try:
        size = shutil.disk_usage(RAM_DIR).total
    except OSError as e:
        return f'no {RAM_DIR}: {e}'
    if size < NEED_SHM_FREE or not os.access(RAM_DIR, os.W_OK):
        return f'{RAM_DIR} is read-only or smaller than {NEED_SHM_FREE >> 20} MiB'
    return None


def run_module(module, run_dir=None):
    in_ram = sys.platform == 'linux'
    if in_ram:
        why = wait_for_memory()
        if why:
            return module, 0.0, 1, f'not run, and no fall-back to disk: {why}'
    # Every user-file location points at a fresh temp dir, so no test can touch a real file.
    with tempfile.TemporaryDirectory(prefix='stile-test-runner-', dir=run_dir) as tmp:
        env = dict(os.environ)
        for name in HOME_VARS:
            env[name] = tmp
        if in_ram:
            env['TMPDIR'] = tmp
        if 'STILE_TEST_GIT' in os.environ:
            env['STILE_TEST_GIT'] = os.environ['STILE_TEST_GIT']
        started = time.monotonic()
        proc = subprocess.run([sys.executable, '-m', 'unittest', 'tests.' + module],
                              cwd=ROOT, env=env, text=True, capture_output=True)
        return module, time.monotonic() - started, proc.returncode, proc.stdout + proc.stderr


def imported(source):
    """Every dotted name a module imports, `from a import b` counting as both a and a.b."""
    names = set()
    with warnings.catch_warnings():
        warnings.simplefilter('ignore', SyntaxWarning)  # a test's own escapes are its run's business
        tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
            names.update(f'{node.module}.{a.name}' for a in node.names)
    return names


def select(changed, tests):
    """(test modules for the changed repo paths, the paths no test maps to); `tests` is {module name: source}.

    A .py file maps to its name (stile/guard/rules.py: test_rules, test_guard_rules) and to the tests that import it
    directly; any other file to the tests that mention its file name. A change under stile/ also runs TREE_SCANS, which
    does not count as testing the changed file."""
    imports = {name: imported(source) for name, source in tests.items()}
    chosen, unmapped = set(), []
    for path in changed:
        parts = Path(path).with_suffix('').parts
        if not path.endswith('.py'):
            found = {n for n, source in tests.items() if Path(path).name in source}
        elif parts[0] == 'tests' and parts[-1].startswith('test_'):
            found = {parts[-1]} & tests.keys()
        else:
            if parts[-1] == '__init__':
                parts = parts[:-1]
            module = '.'.join(parts)
            names = {f'test_{parts[-1]}', 'test_' + '_'.join(parts[1:])}
            found = {n for n in tests if n in names or module in imports[n]}
        chosen |= found
        if parts[0] == 'stile' and path.endswith('.py'):
            chosen |= TREE_SCANS & tests.keys()
        if not found:
            unmapped.append(path)
    return sorted(chosen), unmapped


def changed_paths():
    """Files that differ from where the branch left origin/main, committed or not."""
    def git(*args):
        return subprocess.run(['git', *args], cwd=ROOT, check=True, stdout=subprocess.PIPE, text=True).stdout
    base = git('merge-base', 'HEAD', 'origin/main').strip()
    return sorted(set(git('diff', '--name-only', '--no-renames', base).splitlines()
                      + git('ls-files', '--others', '--exclude-standard').splitlines()))


def disk_written():
    """Bytes this process and the children it has reaped have written to disk (Linux; tmpfs writes do not count,
    and a file deleted before writeback still does). None where it cannot be read."""
    try:
        with open('/proc/self/io') as f:
            return next(int(line.split()[1]) for line in f if line.startswith('write_bytes:'))
    except (OSError, StopIteration):
        return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('-j', '--jobs', type=int, default=min(16, os.cpu_count() or 1))
    parser.add_argument('modules', nargs='*', help='test modules to run (default: all)')
    parser.add_argument('--changed', action='store_true', help='run only the tests of files changed since origin/main')
    parser.add_argument('--warn-write-mb', type=float, help='warn, without failing, when the run writes more than this to disk (Linux)')
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error('--jobs must be positive')
    modules = [m.removeprefix('tests.').removesuffix('.py') for m in args.modules]
    if args.changed:
        if modules:
            parser.error('give --changed or module names, not both')
        tests = {p.stem: p.read_text(encoding='utf-8') for p in (ROOT / 'tests').glob('test_*.py')}
        modules, unmapped = select(changed_paths(), tests)
        if unmapped:
            print('NOT tested here, no test maps to them (CI runs the whole suite):', ' '.join(unmapped))
        if not modules:
            print('no test selected, nothing was run')
            return False
    modules = modules or sorted(p.stem for p in (ROOT / 'tests').glob('test_*.py'))
    in_ram = sys.platform == 'linux'
    if in_ram:
        why = unusable_ram_dir()
        if why:
            print(f'not run, and no fall-back to disk: {why}', file=sys.stderr)
            return True
        sweep(RAM_DIR)
    written_before = disk_written()
    started = time.monotonic()
    count = skipped = 0
    failures = []
    # One folder holds everything the run leaves in RAM, so removing it also removes what tests put beside their own
    # temp dir (a test acting as Windows makes `<dir>\\stile\\state`). Its name says which process owns it (sweep).
    run_folder = tempfile.TemporaryDirectory(
        prefix=f'stile-test-{os.getpid()}-{start_time(os.getpid())}-', dir=RAM_DIR) if in_ram else nullcontext()
    with run_folder as run_dir, ThreadPoolExecutor(max_workers=args.jobs) as executor:
        if run_dir:  # compiled files are writes too, about 5 MB of them in a fresh checkout
            os.environ['PYTHONPYCACHEPREFIX'] = os.path.join(run_dir, 'pycache')
        futures = [executor.submit(run_module, module, run_dir) for module in modules]
        for future in as_completed(futures):
            module, elapsed, returncode, output = future.result()
            match = re.search(r'^Ran (\d+) tests? in ', output, re.MULTILINE)
            skip = re.search(r'skipped=(\d+)', output)
            if match:
                count += int(match.group(1))
            if skip:
                skipped += int(skip.group(1))
            print(f'{module}: {elapsed:.2f}s', 'FAIL' if returncode or not match else 'OK', flush=True)
            if returncode or not match:
                if not match or returncode:
                    output += f'\n[worker exit status {returncode}; ' + ('no test summary: the worker died or never ran the tests]' if not match else 'tests reported]')
                failures.append((module, output))
    for module, output in failures:
        print(f'\n--- {module} ---\n{output}', file=sys.stderr)
    print(f'Ran {count} tests in {time.monotonic() - started:.2f}s (skipped={skipped})')
    written = disk_written()
    if written is not None and written_before is not None:
        mb = (written - written_before) / 1e6
        print(f'Wrote {mb:.1f} MB to disk')
        if args.warn_write_mb is not None and mb > args.warn_write_mb:
            print(f'::warning::The suite wrote {mb:.1f} MB to disk, over {args.warn_write_mb:g} MB: keep temporary files under TMPDIR')
    print('FAILED' if failures else 'OK')
    return bool(failures)


if __name__ == '__main__':
    sys.exit(main())
