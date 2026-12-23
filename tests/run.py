#!/usr/bin/env python3
"""Run the stile test modules concurrently: run.py [-j N] [--changed | module ...].

On Linux every temporary file goes under /dev/shm: the runner waits while memory is short, then stops, and never falls
back to the disk. Tests that need a real disk are listed in tests.fixtures.DISK_TESTS."""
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


def run_module(module):
    in_ram = sys.platform == 'linux'
    if in_ram:
        why = wait_for_memory()
        if why:
            return module, 0.0, 1, f'not run, and no fall-back to disk: {why}'
    # Every user-file location points at a fresh temp dir, so no test can touch a real file.
    with tempfile.TemporaryDirectory(prefix='stile-test-runner-', dir=RAM_DIR if in_ram else None) as tmp:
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
    directly; any other file to the tests that mention its file name."""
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
        if not found and not path.endswith('.md'):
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
    parser.add_argument('--max-write-mb', type=float, help='fail when the run writes more than this to disk (Linux)')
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
            print('no test maps to (CI runs them all):', ' '.join(unmapped))
        if not modules:
            print('no changed module has a test to run')
            return False
    modules = modules or sorted(p.stem for p in (ROOT / 'tests').glob('test_*.py'))
    written_before = disk_written()
    started = time.monotonic()
    count = skipped = 0
    failures = []
    in_ram = sys.platform == 'linux' and os.path.isdir(RAM_DIR)
    with ThreadPoolExecutor(max_workers=args.jobs) as executor, \
            tempfile.TemporaryDirectory(prefix='stile-test-pycache-', dir=RAM_DIR) if in_ram else nullcontext() as pycache:
        if pycache:  # compiled files are writes too, about 5 MB of them in a fresh checkout
            os.environ['PYTHONPYCACHEPREFIX'] = pycache
        futures = [executor.submit(run_module, module) for module in modules]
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
        if args.max_write_mb is not None and mb > args.max_write_mb:
            print(f'over the {args.max_write_mb:g} MB limit: keep temporary files under TMPDIR', file=sys.stderr)
            failures.append(None)
    elif args.max_write_mb is not None:
        print('cannot measure disk writes here, so --max-write-mb cannot hold', file=sys.stderr)
        failures.append(None)
    print('FAILED' if failures else 'OK')
    return bool(failures)


if __name__ == '__main__':
    sys.exit(main())
