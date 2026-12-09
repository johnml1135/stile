#!/usr/bin/env python3
"""Run the stile test modules concurrently: run.py [-j N] [module ...]."""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parent.parent
HOME_VARS = ('HOME', 'USERPROFILE', 'LOCALAPPDATA', 'APPDATA',
             'XDG_CONFIG_HOME', 'XDG_STATE_HOME', 'XDG_DATA_HOME')


def run_module(module):
    # Every user-file location points at a fresh temp dir, so no test can touch a real file.
    with tempfile.TemporaryDirectory(prefix='stile-test-runner-') as tmp:
        env = dict(os.environ)
        for name in HOME_VARS:
            env[name] = tmp
        if 'STILE_TEST_GIT' in os.environ:
            env['STILE_TEST_GIT'] = os.environ['STILE_TEST_GIT']
        started = time.monotonic()
        proc = subprocess.run([sys.executable, '-m', 'unittest', 'tests.' + module],
                              cwd=ROOT, env=env, text=True, capture_output=True)
        return module, time.monotonic() - started, proc.returncode, proc.stdout + proc.stderr


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('-j', '--jobs', type=int, default=min(16, os.cpu_count() or 1))
    parser.add_argument('modules', nargs='*', help='test modules to run (default: all)')
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error('--jobs must be positive')
    modules = [m.removeprefix('tests.').removesuffix('.py') for m in args.modules]
    modules = modules or sorted(p.stem for p in (ROOT / 'tests').glob('test_*.py'))
    started = time.monotonic()
    count = skipped = 0
    failures = []
    with ThreadPoolExecutor(max_workers=args.jobs) as executor:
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
    print('FAILED' if failures else 'OK')
    return bool(failures)


if __name__ == '__main__':
    sys.exit(main())
