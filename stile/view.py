"""`stile view`: the full-screen terminal page over the facts of `stile agents` (docs/queue.md, "The viewer"). Curses
draws; `viewmodel` decides; the work that takes time runs on threads so the screen stays live."""
from __future__ import annotations

import argparse
import os
import signal
import sys
import threading

from . import cli
from .errors import Usage
from .machine import Machine, Placement
from .paths import paths_for
from .viewtext import one_line

REFRESH_S = 5.0  # between snapshots; never under 2 s
TICK_MS = 500  # how often the screen looks for news; a key is handled at once


def _failure(e: Exception) -> list[str]:
    from .viewsummary import SummaryError
    return [one_line(e if isinstance(e, SummaryError) else f"failed: {type(e).__name__}: {e}", 1000)]


class _Pass:
    """One running summary: its pane text, and whether anyone still waits for it."""

    def __init__(self, text: Text, done_before: int):
        self.text, self.done_before, self.wanted = text, done_before, True


class App:
    """The model's panes, and the threads that fill them."""

    def __init__(self, m: Machine, p: Placement, state: str):
        # imported here and below, not at the top: viewdata imports agents, which loads the commands, this module among them
        from .viewmodel import Model
        from .viewsummary import Command, Summaries
        self.m, self.p = m, p
        self.command = Command(m.agents.summarise, state, strip=m.agents.pane_env) if m.agents.summarise else None
        self.summaries = Summaries(self.command, os.path.join(state, "summaries.json")) if self.command else None
        self.model = Model(self.open_body)
        self._passes: dict = {}  # subject -> the summary pass that runs for it
        self._lock = threading.Lock()
        self._shown = None  # the pass the latest summary pane shows

    def open_body(self, action: str, key: str, snap: Snapshot) -> Body:
        from .viewdata import ListPager, LogPager, TailSource, diff_lines
        from .viewmodel import Body, Text
        from .viewsummary import SETUP, agent_job, lead_job, overall_job
        agent = next((a for a in snap.agents if a.key == key), None)
        name = f"{agent.name} {agent.title}".strip() if agent else "everything"
        if action == "tail":
            return Body(f"tail: {name}", ListPager(TailSource(agent.transcript), follow=True))
        if action == "view":
            pager = LogPager(agent.transcript)
            return Body(f"view: {name}  |  {pager.system_note()}", pager)
        if action == "diff":
            text = Text(["reading git..."])
            self._spawn(text, lambda: diff_lines(self.m, self.p, agent, snap.agents))
            return Body(f"diff: {name}", ListPager(text))
        if self.summaries is None:
            return Body(f"summary: {name}", ListPager(Text(SETUP.split("\n"))))
        if agent is None:
            job = overall_job(snap.agents)
        elif agent.kind == "lead":
            job = lead_job(agent, tuple(a for a in snap.agents if a.parent == key and a.state != "lost"))
        else:
            job = agent_job(agent)
        return Body(f"summary: {name}", ListPager(self._summary(job)), close=self._leave)

    def _summary(self, job) -> Text:
        """The text of the pane for `job`: the cached summary, the pass already running for this subject, or a new one.
        Every other pass is told to start no more calls."""
        from .viewmodel import Text
        with self._lock:
            for subject, other in self._passes.items():
                if subject != job.subject:
                    other.wanted = False
            running = self._passes.get(job.subject)
            if running is not None:
                running.wanted = True
                self._shown = running
                return running.text
            hit = self.summaries.cached(job)
            if hit is not None:
                self._shown = None
                return Text(hit.split("\n"))
            self._shown = self._passes[job.subject] = _Pass(Text(["summarising..."]), self.summaries.done)
        threading.Thread(target=self._run_pass, args=(job, self._shown), daemon=True).start()
        return self._shown.text

    def _run_pass(self, job, mine) -> None:
        from .viewsummary import Cancelled
        while True:
            try:
                result = self.summaries.get(job, lambda: not mine.wanted).split("\n")
            except Cancelled:
                with self._lock:
                    if mine.wanted:  # asked for again while it was stopping
                        continue
                    del self._passes[job.subject]
                return
            except Exception as e:  # noqa: BLE001 - a failed pane says why; the screen lives on
                result = _failure(e)
            with self._lock:
                mine.text.result = result
                del self._passes[job.subject]
            return

    def _leave(self) -> None:
        with self._lock:
            for running in self._passes.values():
                running.wanted = False
            self._shown = None

    def _spawn(self, text: Text, work) -> None:
        def run():
            try:
                text.result = work()
            except Exception as e:  # noqa: BLE001 - as above
                text.result = _failure(e)
        threading.Thread(target=run, daemon=True).start()

    def progress(self) -> None:
        """Say how far the summary on screen has come; called by the screen's thread."""
        mine = self._shown
        if mine and mine.text.result is None and self.summaries.calls > mine.done_before:
            mine.text.lines = [f"summarising... {self.summaries.done - mine.done_before} of "
                               f"{self.summaries.calls - mine.done_before} calls done"]

    def close(self) -> None:
        self._leave()
        if self.command:
            self.command.close()


class Refresher:
    """A thread that takes a snapshot every REFRESH_S; `take` hands each one over once."""

    def __init__(self, collect, every_s: float = REFRESH_S):
        self.collect, self.every_s = collect, every_s
        self._latest: Snapshot | None = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        from .viewdata import Snapshot
        last = Snapshot()
        while not self._stop.is_set():
            try:
                last = self.collect()
            except Exception as e:  # noqa: BLE001 - keep the last rows and say what broke
                last = Snapshot(last.agents, one_line(f"refresh failed: {type(e).__name__}: {e}", 200))
            with self._lock:
                self._latest = last
            self._stop.wait(self.every_s)

    def take(self) -> Snapshot | None:
        with self._lock:
            got, self._latest = self._latest, None
            return got

    def stop(self) -> None:
        self._stop.set()


def key_name(curses, got) -> str | None:
    """get_wch's answer as the model's key name."""
    if isinstance(got, str):
        if got in ("\n", "\r"):
            return "enter"
        return "esc" if got == "\x1b" else got
    names = {curses.KEY_UP: "up", curses.KEY_DOWN: "down", curses.KEY_LEFT: "left", curses.KEY_RIGHT: "right",
             curses.KEY_PPAGE: "pgup", curses.KEY_NPAGE: "pgdn", curses.KEY_HOME: "home", curses.KEY_END: "end",
             curses.KEY_ENTER: "enter"}
    return names.get(got)


def _loop(screen, curses, app: App, refresher: Refresher) -> None:
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    screen.timeout(TICK_MS)
    screen.keypad(True)
    drawn = None
    while True:
        snap = refresher.take()
        if snap is not None:
            app.model.set_snapshot(snap)
        app.progress()
        height, width = screen.getmaxyx()
        frame = app.model.render(width, height)
        if (frame, width, height) != drawn:
            drawn = (frame, width, height)
            screen.erase()
            lines, mark = frame
            for y, line in enumerate(lines[:height]):
                attr = curses.A_REVERSE if y == mark else curses.A_BOLD if y == 0 else curses.A_NORMAL
                try:
                    screen.addstr(y, 0, line, attr)
                except UnicodeError:  # a terminal that is not UTF-8
                    screen.addstr(y, 0, line.encode("ascii", "replace").decode()[:max(width - 1, 0)], attr)
                except curses.error:
                    pass  # the last cell of the screen cannot be written without scrolling
            screen.refresh()
        try:
            got = screen.get_wch()
        except curses.error:
            continue  # no key within the tick
        except KeyboardInterrupt:
            return
        if got == curses.KEY_RESIZE:
            curses.update_lines_cols()
            screen.clear()
            drawn = None
            continue
        name = key_name(curses, got)
        if name and app.model.key(name) == "quit":
            return


def _stop_signal(signum, frame):
    raise KeyboardInterrupt  # curses.wrapper restores the terminal on the way out


def run_screen(m: Machine, p: Placement, config_dirs: list[str] | None) -> None:
    import curses
    import locale
    from .viewdata import Collector
    locale.setlocale(locale.LC_ALL, "")
    os.environ.setdefault("ESCDELAY", "25")
    app = App(m, p, os.path.join(paths_for(p, os.environ).state, "view"))
    refresher = Refresher(Collector(m, p, config_dirs=config_dirs))
    old = {s: signal.signal(s, _stop_signal) for s in (signal.SIGTERM, signal.SIGHUP)}
    refresher.thread.start()
    try:
        curses.wrapper(_loop, curses, app, refresher)
    except curses.error as e:
        raise Usage(f"stile view cannot use this terminal (TERM={os.environ.get('TERM', '')!r}): {e}") from e
    except KeyboardInterrupt:
        pass
    finally:
        refresher.stop()
        app.close()
        for s, handler in old.items():
            signal.signal(s, handler)


def cmd_view(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    if p != "wsl":
        raise Usage("stile view needs curses and /proc, which Windows lacks: run it on WSL")
    if args.json:
        raise Usage("stile view is a screen; use `stile agents --json`")
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise Usage("stile view needs a terminal; for a text report use `stile agents`")
    run_screen(m, p, list(args.config_dir) if args.config_dir else None)
    return {}


def _configure(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("--config-dir", action="append", metavar="DIR",
                     help="read this Claude config root instead of the machine file's [agents] config_dirs (repeat for more)")


cli.register("view", _configure, cmd_view)
