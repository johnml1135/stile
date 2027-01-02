"""Unit tests for `stile agents restart` (stile/agent_restart.py). Fully mocked: zero real kills or herdr calls."""
import contextlib
import io
import json
import os
import signal
import subprocess
import tempfile
import unittest
from unittest import mock

from stile import agent_restart as ar
from stile import cli, ram
from stile.errors import Usage
from tests.fixtures import machine_from_raw, min_raw
from tests.test_ram import FakeRamReader, make_meminfo, proc


class FakeClock:
    def __init__(self, start=0.0):
        self.t = start

    def now(self):
        return self.t

    def sleep(self, dt):
        self.t += dt


class HelperTest(unittest.TestCase):
    def test_normalize_pane_id(self):
        self.assertEqual(ar.normalize_pane_id("w3:p84"), "w3:p84")
        self.assertEqual(ar.normalize_pane_id("wsl:w3:p84"), "w3:p84")
        self.assertEqual(ar.normalize_pane_id(" wsl:w1:pKF "), "w1:pKF")
        with self.assertRaises(Usage):
            ar.normalize_pane_id("wsl:")

    def test_build_fresh_command_strips_resume_flags_and_preserves_settings(self):
        cmd = ar.build_fresh_command(
            "claude",
            [
                "claude", "--model", "opus", "--effort", "high",
                "--resume", "old-id", "-r", "other", "--session-id=xyz",
                "-c", "--continue", "--fork-session",
                "--permission-mode", "acceptEdits",
                "--add-dir", "/home/u/my dir",
                "old initial prompt",
            ],
            cwd="/home/u/work",
            env={"CLAUDE_CONFIG_DIR": "/home/u/.claude-alt"},
        )
        self.assertEqual(
            cmd,
            "cd /home/u/work && CLAUDE_CONFIG_DIR=/home/u/.claude-alt "
            "claude --model opus --effort high --permission-mode acceptEdits --add-dir '/home/u/my dir'",
        )

    def test_build_fresh_command_agy_and_node_wrapper(self):
        cmd = ar.build_fresh_command(
            "agy",
            ["/usr/local/bin/agy", "--conversation=11111111-2222-3333-4444-555555555555", "--model", "gemini"],
            cwd="/home/u/repo",
            env={"CLAUDE_CONFIG_DIR": "/should-not-appear"},
        )
        self.assertEqual(cmd, "cd /home/u/repo && /usr/local/bin/agy --model gemini")

        node_cmd = ar.build_fresh_command(
            "claude",
            ["node", "/opt/claude-code/cli.js", "--resume=abc", "--autocompact", "true"],
        )
        self.assertEqual(node_cmd, "node /opt/claude-code/cli.js --autocompact true")

    def test_extract_agy_conversation(self):
        text = "Goodbye!\nResume with:\n  agy --conversation=12345678-aaaa-bbbb-cccc-1234567890ab\n"
        self.assertEqual(ar.extract_agy_conversation(text), "12345678-aaaa-bbbb-cccc-1234567890ab")
        self.assertIsNone(ar.extract_agy_conversation("no id here"))

    def test_find_old_session_id_claude_and_agy(self):
        def fake_json(path):
            if path.replace("\\", "/") == "/home/u/.claude-alt/sessions/111.json":
                return {"sessionId": "claude-sess-42"}
            return None

        self.assertEqual(
            ar.find_old_session_id(
                "claude", 111, ["claude"], {"CLAUDE_CONFIG_DIR": "/home/u/.claude-alt"},
                None, ("/home/u/.claude",), read_json=fake_json,
            ),
            "claude-sess-42",
        )
        self.assertEqual(
            ar.find_old_session_id(
                "agy", 222, ["agy", "--conversation", "uuid-argv"], {},
                {"agent_session": {"value": "uuid-herdr"}}, (),
            ),
            "uuid-argv",
        )
        self.assertEqual(
            ar.find_old_session_id(
                "agy", 222, ["agy"], {},
                {"agent_session": {"value": "uuid-herdr"}}, (),
            ),
            "uuid-herdr",
        )

    def test_build_fresh_command_agy_flags_and_bare_resume(self):
        cmd = ar.build_fresh_command(
            "agy",
            [
                "agy", "-i", "old interactive prompt", "--prompt-interactive=hi",
                "-p", "oneshot", "--print", "other", "--prompt", "task",
                "--project", "demo", "--log-file", "/tmp/agy.log",
                "--json-schema", "schema.json", "--print-timeout", "60",
                "--hub-port", "9999", "--model", "gemini-pro",
            ],
        )
        self.assertEqual(
            cmd,
            "agy --project demo --log-file /tmp/agy.log --json-schema schema.json "
            "--print-timeout 60 --hub-port 9999 --model gemini-pro",
        )
        bare = ar.build_fresh_command("claude", ["claude", "--resume", "--model", "opus", "-r", "--effort", "high"])
        self.assertEqual(bare, "claude --model opus --effort high")

    def test_default_handoff_prompt_is_concise(self):
        text = ar.default_handoff_prompt("agy", 950.4, 1200.2, "abc-123")
        self.assertIn("950 MB swap", text)
        self.assertIn("1200 MB RSS", text)
        self.assertIn("abc-123", text)
        self.assertIn("agy", text)


class ScreenSafetyTest(unittest.TestCase):
    def test_empty_composer_is_safe(self):
        screen = (
            "Done.\n"
            "────────────────────────────────────────\n"
            ">\n"
            "────────────────────────────────────────\n"
            "? for shortcuts   auto · 0 subagents\n"
        )
        self.assertEqual(ar.check_screen_safety(screen), [])

    def test_agy_mode_placeholder_treated_as_empty_composer(self):
        rule = "────────────────────────────────────────\n"
        for body in (
            "> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)\n",
            "❯ Plan mode: read-only planning (shift+tab to cycle)\n",
            "> Accept edits mode: edits auto-approved (shift+tab to cycle)\n",
            ">\n  Auto mode: edits & safe commands auto-approved (shift+tab to cycle)\n",
            "> Auto mode: edits & safe commands\n  auto-approved (shift+tab to cycle)\n",
        ):
            screen = rule + body + rule + "? for shortcuts\n"
            with self.subTest(body=body):
                self.assertEqual(ar.check_screen_safety(screen), [])
                self.assertTrue(ar._has_framed_empty_composer(screen))

    def test_unframed_agy_placeholder_is_safe_but_user_prompts_are_drafts(self):
        self.assertEqual(
            ar.check_screen_safety("> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)\n"),
            [],
        )
        long_prompt = "> Auto mode: " + ("please keep this real user draft " * 4) + "(shift+tab to cycle)\n"
        rule = "────────────────────────────────────────\n"
        for draft in (
            "> explain what Auto mode: edits & safe commands auto-approved (shift+tab to cycle)\n",
            "> hello (shift+tab to cycle)\n",
            "> Fix the mode hint \"(shift+tab to cycle)\"\n",
            "> Auto mode: let's ship this\n",
            "> Auto mode: edits\n> more text (shift+tab to cycle)\n",
            long_prompt,
        ):
            with self.subTest(draft=draft):
                reasons = ar.check_screen_safety(draft)
                self.assertIn("unsent draft in composer", reasons)
                framed = rule + draft + rule
                self.assertIn("unsent draft in composer", ar.check_screen_safety(framed))
                self.assertFalse(ar._has_framed_empty_composer(framed))

    def test_narrow_truncated_agy_mode_placeholder_treated_as_empty_composer(self):
        rule = "────────────────────────────────────────────────────\n"
        for body in (
            "> Auto mode: edits & safe commands auto-approved...\n",
            "> Auto mode: edits & safe commands auto-approved…\n",
            "> Auto mode: edits & safe commands...\n",
            "> Auto mode: edits & safe commands ...\n",
            "> Auto mode: edits & safe commands auto-approved (shift+t...\n",
            "> Auto mode: edits & safe\n  commands auto-approved...\n",
            "❯ Plan mode: read-only planning...\n",
            "❯ Plan mode: read-only plann…\n",
            "> Accept edits mode: edits auto-approved...\n",
        ):
            screen = rule + body + rule + "? for shortcuts          auto · medium\n"
            with self.subTest(body=body):
                self.assertEqual(ar.check_screen_safety(screen), [])
                self.assertTrue(ar._has_framed_empty_composer(screen))
        self.assertEqual(
            ar.check_screen_safety("> Auto mode: edits & safe commands auto-approved...\n"),
            [],
        )

    def test_user_draft_ending_in_ellipsis_still_blocked(self):
        rule = "────────────────────────────────────────────────────\n"
        for draft in (
            "> fix the bug...\n",
            "> fix the bug…\n",
            "> Auto mode: fix the bug...\n",
            "> Plan mode: review the PR...\n",
            "> Accept edits mode: accept my patch...\n",
            "> Ask mode: fix the login bug...\n",
            "> Auto mode: ...\n",
            "> Auto mode: e...\n",
            "> Auto mode: edits & safe commands auto-approved....\n",
            "> Auto mode: edits\n> more text...\n",
        ):
            with self.subTest(draft=draft):
                reasons = ar.check_screen_safety(draft)
                self.assertIn("unsent draft in composer", reasons)
                framed = rule + draft + rule
                self.assertIn("unsent draft in composer", ar.check_screen_safety(framed))
                self.assertFalse(ar._has_framed_empty_composer(framed))

    def test_unsent_draft_detected(self):
        screen = (
            "────────────────────────────────────────\n"
            "❯ half-written message\n"
            "────────────────────────────────────────\n"
        )
        reasons = ar.check_screen_safety(screen)
        self.assertTrue(any("draft" in r for r in reasons), reasons)

    def test_multiline_draft_detected(self):
        screen = (
            "────────────────────────────────────────\n"
            ">\n"
            "second line\n"
            "────────────────────────────────────────\n"
        )
        reasons = ar.check_screen_safety(screen)
        self.assertTrue(any("draft" in r for r in reasons), reasons)

    def test_active_subagent_footer_and_panel_detected(self):
        screen = (
            "────────────────────────────────────────\n"
            ">\n"
            "────────────────────────────────────────\n"
            "  ● Agent(worker: running build)\n"
            "────────────────────────────────────────\n"
            "? for shortcuts   auto · 1 subagent · /agents\n"
        )
        reasons = ar.check_screen_safety(screen)
        self.assertTrue(any("subagent" in r for r in reasons), reasons)

    def test_panel_below_composer_still_detects_draft_and_prose_above_ignored(self):
        screen = (
            "Assistant prose: Do you want to proceed? Trust this folder.\n"
            "line 1\nline 2\nline 3\nline 4\nline 5\nline 6\n"
            "────────────────────────────────────────\n"
            ">\n"
            "unfinished second line\n"
            "────────────────────────────────────────\n"
            "  Task panel row 1\n"
            "────────────────────────────────────────\n"
            "? for shortcuts\n"
        )
        reasons = ar.check_screen_safety(screen)
        self.assertIn("unsent draft in composer", reasons)
        self.assertFalse(any("modal" in r for r in reasons), reasons)

    def test_modal_dialogs_detected(self):
        for modal in (
            "Do you want to proceed?\n1. Yes\n2. No\n",
            "Trust this folder?\n1. Yes\n2. No\n",
            "Run command?\nAllow once   Allow always   Deny\n",
            "Continue? [y/N]\n",
            "Select option  ↑/↓ to navigate  Esc to cancel\n",
        ):
            with self.subTest(modal=modal):
                reasons = ar.check_screen_safety(modal)
                self.assertTrue(any("modal" in r for r in reasons), reasons)


class RestartFlowTest(unittest.TestCase):
    def setUp(self):
        raw = min_raw()
        raw["placements"]["wsl"]["admit"] = {"reserve_mem_gb": 6.0, "load_per_core": 2.5}
        raw["agents"] = {"config_dirs": ["/home/u/.claude"]}
        self.m = machine_from_raw(raw)

    def _cg(self, pane):
        return f"/user.slice/user-1000.slice/user@1000.service/stile.slice/stile-agents.slice/pane-{pane.replace(':', '-')}.scope"

    IDLE_SCREEN = "────────────────────────\n>\n────────────────────────\n? for shortcuts\n"

    def _make_run(self, herdr_agents, *, screen=IDLE_SCREEN, exit_text="", launch_rc=0, prompt_rc=0, calls=None,
                  on_launch=None, post_launch_status="idle", read_rc=0, post_session_id=None,
                  agents_fn=None):
        calls = calls if calls is not None else []
        launched = {"done": False}

        def fake_run(argv, **kw):
            calls.append(list(argv))
            if argv[:3] == ["herdr", "agent", "list"]:
                if agents_fn is not None:
                    agents = agents_fn(launched["done"])
                else:
                    agents = list(herdr_agents.values())
                    if launched["done"]:
                        agents = [
                            {
                                **a,
                                "agent_status": post_launch_status,
                                **({"agent_session": {"value": post_session_id}} if post_session_id else {}),
                            }
                            for a in agents
                        ]
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"result": {"agents": agents}}), stderr="")
            if argv[:3] == ["herdr", "pane", "list"]:
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"result": {"panes": []}}), stderr="")
            if argv[:3] == ["herdr", "pane", "read"]:
                src = argv[argv.index("--source") + 1] if "--source" in argv else "visible"
                if src == "visible" and read_rc != 0:
                    return subprocess.CompletedProcess(argv, read_rc, stdout="", stderr="pane read failed")
                return subprocess.CompletedProcess(argv, 0, stdout=exit_text if src == "recent" else screen, stderr="")
            if argv[:3] == ["herdr", "pane", "run"]:
                launched["done"] = True
                if on_launch:
                    on_launch()
                return subprocess.CompletedProcess(argv, launch_rc, stdout="", stderr="launch err" if launch_rc else "")
            if argv[:3] == ["herdr", "agent", "prompt"]:
                return subprocess.CompletedProcess(argv, prompt_rc, stdout="", stderr="prompt err" if prompt_rc else "")
            raise AssertionError(f"unexpected command: {argv}")

        return fake_run, calls

    def test_self_pane_always_refused_even_with_force(self):
        procs = {
            10: proc(comm="agy", argv=["agy"], cgroup=self._cg("w1:p1"), swap_mb=900, rss_mb=500),
        }
        rd = FakeRamReader(make_meminfo(mem_total_gb=32, mem_avail_gb=8, swap_total_gb=16, swap_free_gb=8), procs=procs)
        agents = {"w1:p1": {"pane_id": "w1:p1", "agent": "agy", "agent_status": "idle"}}
        run, calls = self._make_run(agents)
        deps = ar.RestartDeps(reader=rd, run=run, environ={"HERDR_PANE_ID": "wsl:w1:p1"}, killer=mock.Mock())
        res = ar.run_restart(self.m, "wsl", panes=["w1:p1"], until_open=False, dry_run=False, force=True,
                             prompt_override=None, deps=deps)
        self.assertEqual(res["_exit"], 1)
        self.assertEqual(res["skipped"][0]["reasons"], ["cannot restart self pane"])
        self.assertTrue(res["skipped"][0]["hard_block"])
        deps.killer.assert_not_called()

    def test_refuses_working_state_and_live_child_unless_force(self):
        cg = self._cg("w1:p2")
        procs = {
            20: proc(comm="claude", argv=["claude"], cgroup=cg, swap_mb=500, rss_mb=500),
            21: proc(comm="python3", argv=["python3", "tool.py"], ppid=20, cgroup=cg),
            # Child in run-*.scope must NOT trigger the live child refusal.
            22: proc(comm="rustc", argv=["rustc"], ppid=20,
                     cgroup="/user.slice/user-1000.slice/user@1000.service/stile.slice/stile-normal.slice/run-1.scope"),
        }
        rd = FakeRamReader(make_meminfo(), procs=procs)
        agents = {"w1:p2": {"pane_id": "w1:p2", "agent": "claude", "agent_status": "working"}}
        run, _ = self._make_run(agents)
        deps = ar.RestartDeps(reader=rd, run=run, environ={}, killer=mock.Mock())
        res = ar.run_restart(self.m, "wsl", panes=["w1:p2"], until_open=False, dry_run=False, force=False,
                             prompt_override=None, deps=deps)
        self.assertEqual(res["_exit"], 1)
        reasons = res["skipped"][0]["reasons"]
        self.assertTrue(any("state" in r for r in reasons), reasons)
        self.assertTrue(any("python3(21)" in r for r in reasons), reasons)
        self.assertFalse(any("rustc" in r for r in reasons), reasons)
        deps.killer.assert_not_called()

    def test_refuses_blocked_state_unless_force(self):
        cg = self._cg("w1:p2b")
        procs = {25: proc(comm="agy", argv=["agy"], cgroup=cg, swap_mb=500, rss_mb=500)}
        rd = FakeRamReader(make_meminfo(), procs=procs)
        agents = {"w1:p2b": {"pane_id": "w1:p2b", "agent": "agy", "agent_status": "blocked"}}
        run, _ = self._make_run(agents)
        deps = ar.RestartDeps(reader=rd, run=run, environ={}, killer=mock.Mock())
        res = ar.run_restart(self.m, "wsl", panes=["w1:p2b"], until_open=False, dry_run=False, force=False,
                             prompt_override=None, deps=deps)
        self.assertEqual(res["_exit"], 1)
        self.assertTrue(any("state" in r and "blocked" in r for r in res["skipped"][0]["reasons"]))
        deps.killer.assert_not_called()

        # --force overrides blocked (it is not a hard block).
        reasons, hard = ar.evaluate_pane(
            "w1:p2b",
            {"pane": "w1:p2b", "pid": 25, "kind": "agy", "swap_mb": 500.0, "rss_mb": 500.0, "state": "blocked"},
            agents, {}, force=True, deps=deps,
        )
        self.assertEqual((reasons, hard), ([], False))

    def test_happy_path_agy_captures_exit_conversation_and_prompts_once(self):
        cg = self._cg("w3:p84")
        procs = {
            100: proc(comm="agy", argv=["agy", "--model", "gemini-pro"], cgroup=cg, swap_mb=1200, rss_mb=800, cwd="/home/u/proj"),
        }
        rd = FakeRamReader(make_meminfo(mem_total_gb=32, mem_avail_gb=8, swap_total_gb=16, swap_free_gb=8), procs=procs)
        clock = FakeClock()
        agents = {"w3:p84": {"pane_id": "w3:p84", "agent": "agy", "agent_status": "idle"}}

        def on_kill(pid, sig):
            self.assertEqual(pid, 100)
            self.assertEqual(sig, getattr(signal, "SIGTERM", 15))
            rd._procs.pop(100, None)

        def on_launch():
            rd._procs[200] = proc(comm="agy", argv=["agy", "--model", "gemini-pro"], cgroup=cg, swap_mb=0, rss_mb=150)

        idle_screen = "────────────────────────\n>\n────────────────────────\n? for shortcuts\n"
        exit_text = "Session ended.\nagy --conversation=aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee\n"
        run, calls = self._make_run(agents, screen=idle_screen, exit_text=exit_text, on_launch=on_launch)
        deps = ar.RestartDeps(reader=rd, run=run, killer=on_kill, sleep=clock.sleep, clock=clock.now, environ={})

        res = ar.run_restart(self.m, "wsl", panes=["wsl:w3:p84"], until_open=False, dry_run=False, force=False,
                             prompt_override=None, deps=deps)
        self.assertEqual(res["_exit"], 0, res)
        self.assertEqual(res["status"], "ok")
        r = res["restarted"][0]
        self.assertEqual((r["pane"], r["old_pid"], r["new_pid"]), ("w3:p84", 100, 200))
        self.assertEqual(r["old_session_id"], "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
        self.assertTrue(r["prompt_sent"])

        run_calls = [c for c in calls if c[:3] == ["herdr", "pane", "run"]]
        self.assertEqual(len(run_calls), 1)
        self.assertNotIn("--", run_calls[0])
        self.assertEqual(run_calls[0], ["herdr", "pane", "run", "w3:p84", "cd /home/u/proj && agy --model gemini-pro"])

        prompt_calls = [c for c in calls if c[:3] == ["herdr", "agent", "prompt"]]
        self.assertEqual(len(prompt_calls), 1)
        self.assertIn("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", prompt_calls[0][4])

    def test_sigterm_timeout_without_force_aborts_without_launch(self):
        cg = self._cg("w1:p5")
        procs = {50: proc(comm="claude", argv=["claude"], cgroup=cg, swap_mb=700, rss_mb=400)}
        rd = FakeRamReader(make_meminfo(), procs=procs)
        clock = FakeClock()
        agents = {"w1:p5": {"pane_id": "w1:p5", "agent": "claude", "agent_status": "idle"}}
        run, calls = self._make_run(agents)
        signals = []
        deps = ar.RestartDeps(reader=rd, run=run, killer=lambda pid, sig: signals.append((pid, sig)),
                              sleep=clock.sleep, clock=clock.now, environ={})
        res = ar.run_restart(self.m, "wsl", panes=["w1:p5"], until_open=False, dry_run=False, force=False,
                             prompt_override=None, deps=deps)
        self.assertEqual(res["_exit"], 1)
        self.assertEqual(len(signals), 1)
        self.assertIn("still alive", res["errors"][0]["error"])
        self.assertFalse(any(c[:3] == ["herdr", "pane", "run"] for c in calls))

    @unittest.skipUnless(hasattr(signal, "SIGKILL"), "SIGKILL is POSIX-only")
    def test_sigterm_timeout_with_force_sends_sigkill(self):
        cg = self._cg("w1:p6")
        procs = {60: proc(comm="claude", argv=["claude"], cgroup=cg, swap_mb=700, rss_mb=400)}
        rd = FakeRamReader(make_meminfo(), procs=procs)
        clock = FakeClock()
        agents = {"w1:p6": {"pane_id": "w1:p6", "agent": "claude", "agent_status": "idle"}}
        signals = []

        def on_kill(pid, sig):
            signals.append(sig)
            if sig == signal.SIGKILL:
                rd._procs.pop(pid, None)

        def on_launch():
            rd._procs[61] = proc(comm="claude", argv=["claude"], cgroup=cg, swap_mb=0, rss_mb=150)

        run, _ = self._make_run(agents, on_launch=on_launch)
        deps = ar.RestartDeps(reader=rd, run=run, killer=on_kill, sleep=clock.sleep, clock=clock.now, environ={})
        res = ar.run_restart(self.m, "wsl", panes=["w1:p6"], until_open=False, dry_run=False, force=True,
                             prompt_override="resume from notes", deps=deps)
        self.assertEqual(res["_exit"], 0, res)
        self.assertEqual(signals, [signal.SIGTERM, signal.SIGKILL])
        self.assertEqual(res["restarted"][0]["stop_detail"], "stopped (SIGKILL)")

    def test_until_open_no_op_when_gate_already_open(self):
        rd = FakeRamReader(make_meminfo(mem_total_gb=32, mem_avail_gb=20, swap_total_gb=16, swap_free_gb=10))
        run, _ = self._make_run({})
        deps = ar.RestartDeps(reader=rd, run=run, killer=mock.Mock(), environ={})
        res = ar.run_restart(self.m, "wsl", panes=[], until_open=True, dry_run=False, force=False,
                             prompt_override=None, deps=deps)
        self.assertEqual(res["status"], "already_open")
        self.assertEqual(res["_exit"], 0)
        self.assertEqual(res["restarted"], [])
        deps.killer.assert_not_called()

    def test_until_open_skips_unsafe_and_stops_when_gate_opens(self):
        procs = {
            10: proc(comm="agy", argv=["agy"], cgroup=self._cg("w1:p1"), swap_mb=2000, rss_mb=500),  # working -> skip
            20: proc(comm="agy", argv=["agy"], cgroup=self._cg("w1:p2"), swap_mb=1500, rss_mb=500),  # safe -> restart (opens gate)
            30: proc(comm="agy", argv=["agy"], cgroup=self._cg("w1:p3"), swap_mb=1000, rss_mb=500),  # untouched once open
        }
        # Start blocked: 8 GB avail (short), 8/16 GB swap used (50% >= 35%).
        rd = FakeRamReader(make_meminfo(mem_total_gb=32, mem_avail_gb=8, swap_total_gb=16, swap_free_gb=8), procs=procs)
        clock = FakeClock()
        agents = {
            "w1:p1": {"pane_id": "w1:p1", "agent": "agy", "agent_status": "working"},
            "w1:p2": {"pane_id": "w1:p2", "agent": "agy", "agent_status": "idle"},
            "w1:p3": {"pane_id": "w1:p3", "agent": "agy", "agent_status": "done"},
        }

        def on_kill(pid, sig):
            rd._procs.pop(pid, None)
            # Reclaiming w1:p2 drops swap to 25% -> gate opens!
            rd._meminfo = make_meminfo(mem_total_gb=32, mem_avail_gb=10, swap_total_gb=16, swap_free_gb=12)

        def on_launch():
            rd._procs[200] = proc(comm="agy", argv=["agy"], cgroup=self._cg("w1:p2"), swap_mb=0, rss_mb=100)

        run, _ = self._make_run(agents, on_launch=on_launch)
        deps = ar.RestartDeps(reader=rd, run=run, killer=on_kill, sleep=clock.sleep, clock=clock.now, environ={})
        res = ar.run_restart(self.m, "wsl", panes=[], until_open=True, dry_run=False, force=False,
                             prompt_override=None, deps=deps)
        self.assertEqual(res["status"], "open")
        self.assertEqual(res["_exit"], 0)
        self.assertEqual([r["pane"] for r in res["skipped"]], ["w1:p1"])
        self.assertEqual([r["pane"] for r in res["restarted"]], ["w1:p2"])
        self.assertTrue(res["gate_opened"])

    def test_until_open_dry_run_plans_all_safe_candidates(self):
        procs = {
            10: proc(comm="agy", argv=["agy"], cgroup=self._cg("w1:p1"), swap_mb=2000, rss_mb=500),
            20: proc(comm="claude", argv=["claude"], cgroup=self._cg("w1:p2"), swap_mb=1500, rss_mb=500),
        }
        rd = FakeRamReader(make_meminfo(mem_total_gb=32, mem_avail_gb=8, swap_total_gb=16, swap_free_gb=8), procs=procs)
        agents = {
            "w1:p1": {"pane_id": "w1:p1", "agent": "agy", "agent_status": "idle"},
            "w1:p2": {"pane_id": "w1:p2", "agent": "claude", "agent_status": "done"},
        }
        run, _ = self._make_run(agents)
        deps = ar.RestartDeps(reader=rd, run=run, killer=mock.Mock(), environ={})
        res = ar.run_restart(self.m, "wsl", panes=[], until_open=True, dry_run=True, force=False,
                             prompt_override=None, deps=deps)
        self.assertEqual(res["status"], "dry_run")
        self.assertEqual([r["pane"] for r in res["planned"]], ["w1:p1", "w1:p2"])
        deps.killer.assert_not_called()

    def test_cli_parses_restart_and_adopt_and_prompt_file(self):
        parser = cli.build_parser()
        ns = parser.parse_args(["agents", "restart", "w1:p1", "wsl:w2:p2", "--dry-run", "--force", "--timeout", "20"])
        self.assertEqual((ns.action, ns.panes, ns.dry_run, ns.force, ns.timeout), ("restart", ["w1:p1", "wsl:w2:p2"], True, True, 20.0))

        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as f:
            f.write("Custom handoff instructions.\n")
            path = f.name
        self.addCleanup(lambda: os.path.exists(path) and os.unlink(path))

        captured = {}

        def fake_run_restart(m, p, **kw):
            captured.update(kw)
            return {
                "status": "dry_run", "mode": "explicit", "dry_run": True,
                "before": {"host": {"swap_used_mb": 0, "swap_total_mb": 1000, "swap_used_pct": 0, "mem_available_mb": 1000},
                           "gate": {"normal": {"status": "OPEN"}}},
                "after": {"host": {"swap_used_mb": 0, "swap_total_mb": 1000, "swap_used_pct": 0, "mem_available_mb": 1000},
                          "gate": {"normal": {"status": "OPEN"}}},
                "restarted": [], "planned": [], "skipped": [], "errors": [], "gate_opened": True, "_exit": 0,
            }

        with (
            mock.patch("stile.cli.detect", return_value="wsl"),
            mock.patch("stile.cli.load", return_value=self.m),
            mock.patch("stile.agent_restart.run_restart", side_effect=fake_run_restart),
        ):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(["agents", "restart", "w1:p1", "--dry-run", "--prompt-file", path, "--json"])
        self.assertEqual(code, 0, err.getvalue())
        self.assertEqual(captured["prompt_override"], "Custom handoff instructions.")
        self.assertEqual(captured["panes"], ["w1:p1"])
        self.assertTrue(json.loads(out.getvalue())["ok"])

    def test_screen_read_failure_fails_closed_without_force(self):
        cg = self._cg("w1:p7")
        procs = {70: proc(comm="agy", argv=["agy"], cgroup=cg, swap_mb=800, rss_mb=400)}
        rd = FakeRamReader(make_meminfo(), procs=procs)
        agents = {"w1:p7": {"pane_id": "w1:p7", "agent": "agy", "agent_status": "idle"}}
        run, _ = self._make_run(agents, read_rc=1)
        deps = ar.RestartDeps(reader=rd, run=run, killer=mock.Mock(), environ={})
        res = ar.run_restart(self.m, "wsl", panes=["w1:p7"], until_open=False, dry_run=False, force=False,
                             prompt_override=None, deps=deps)
        self.assertEqual(res["_exit"], 1)
        self.assertTrue(any("cannot read pane screen" in r for r in res["skipped"][0]["reasons"]))
        deps.killer.assert_not_called()

    def test_non_agent_pid_is_hard_blocked_even_with_force(self):
        cg = self._cg("w1:p8")
        procs = {80: proc(comm="node", argv=["node", "mcp-server.js"], cgroup=cg, swap_mb=900, rss_mb=500)}
        rd = FakeRamReader(make_meminfo(), procs=procs)
        agents = {"w1:p8": {"pane_id": "w1:p8", "agent": "claude", "agent_status": "idle"}}
        run, _ = self._make_run(agents)
        deps = ar.RestartDeps(reader=rd, run=run, killer=mock.Mock(), environ={})
        pane_row = {"pane": "w1:p8", "pid": 80, "kind": "claude", "swap_mb": 900.0, "rss_mb": 500.0, "state": "idle"}
        reasons, hard = ar.evaluate_pane("w1:p8", pane_row, agents, {}, force=True, deps=deps)
        self.assertTrue(hard)
        self.assertTrue(any("not a verified claude/agy process" in r for r in reasons), reasons)

    def test_wait_for_agent_ready_allows_retained_session_and_rejects_bare_prompt_and_trust_modal(self):
        cg = self._cg("w1:p9")
        procs = {91: proc(comm="agy", argv=["agy"], cgroup=cg)}
        rd = FakeRamReader(make_meminfo(), procs=procs)
        agents_stale_sid = {"w1:p9": {"pane_id": "w1:p9", "agent": "agy", "agent_status": "idle",
                                      "agent_session": {"value": "old-sid"}}}
        # Fresh agy retains old session id in herdr until first prompt -> still ready!
        clock = FakeClock()
        run_stale, _ = self._make_run(agents_stale_sid, screen=self.IDLE_SCREEN)
        deps = ar.RestartDeps(reader=rd, run=run_stale, sleep=clock.sleep, clock=clock.now, environ={})
        new_pid, ready = ar.wait_for_agent_ready("w1:p9", 90, ("HERDR_PANE_ID",), 1.0, deps)
        self.assertEqual((new_pid, ready), (91, True))

        # Bare '>' in scrollback (not framed) -> times out.
        clock = FakeClock()
        agents_new = {"w1:p9": {"pane_id": "w1:p9", "agent": "agy", "agent_status": "idle",
                                "agent_session": {"value": "new-sid"}}}
        run_bare, _ = self._make_run(agents_new, screen="quoted text\n>\n")
        deps = ar.RestartDeps(reader=rd, run=run_bare, sleep=clock.sleep, clock=clock.now, environ={})
        _, ready = ar.wait_for_agent_ready("w1:p9", 90, ("HERDR_PANE_ID",), 1.0, deps)
        self.assertFalse(ready)

        # Startup trust modal -> times out.
        clock = FakeClock()
        run_modal, _ = self._make_run(agents_new, screen="Trust this folder?\n1. Yes\n2. No\n")
        deps = ar.RestartDeps(reader=rd, run=run_modal, sleep=clock.sleep, clock=clock.now, environ={})
        _, ready = ar.wait_for_agent_ready("w1:p9", 90, ("HERDR_PANE_ID",), 1.0, deps)
        self.assertFalse(ready)

        # Fresh session + framed empty composer + no modal -> ready!
        clock = FakeClock()
        run_ok, _ = self._make_run(agents_new, screen=self.IDLE_SCREEN)
        deps = ar.RestartDeps(reader=rd, run=run_ok, sleep=clock.sleep, clock=clock.now, environ={})
        new_pid, ready = ar.wait_for_agent_ready("w1:p9", 90, ("HERDR_PANE_ID",), 1.0, deps)
        self.assertEqual((new_pid, ready), (91, True))

        # Fresh agy session showing Auto mode placeholder -> ready even with retained old session id!
        clock = FakeClock()
        placeholder_screen = (
            "────────────────────────────────────────\n"
            "> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)\n"
            "────────────────────────────────────────\n"
        )
        run_ph, _ = self._make_run(agents_stale_sid, screen=placeholder_screen)
        deps = ar.RestartDeps(reader=rd, run=run_ph, sleep=clock.sleep, clock=clock.now, environ={})
        new_pid, ready = ar.wait_for_agent_ready("w1:p9", 90, ("HERDR_PANE_ID",), 1.0, deps)
        self.assertEqual((new_pid, ready), (91, True))

        # Narrow-pane truncated placeholder (... and …) -> ready even with retained old session id!
        for tail in ("...", "…"):
            with self.subTest(tail=tail):
                clock = FakeClock()
                narrow_screen = (
                    "────────────────────────────────────────────────────\n"
                    f"> Auto mode: edits & safe commands auto-approved{tail}\n"
                    "────────────────────────────────────────────────────\n"
                )
                run_narrow, _ = self._make_run(agents_stale_sid, screen=narrow_screen)
                deps = ar.RestartDeps(reader=rd, run=run_narrow, sleep=clock.sleep, clock=clock.now, environ={})
                new_pid, ready = ar.wait_for_agent_ready("w1:p9", 90, ("HERDR_PANE_ID",), 1.0, deps)
                self.assertEqual((new_pid, ready), (91, True))

    def test_restart_settle_delay_and_post_send_no_enter_when_submitted_or_busy(self):
        rule = "────────────────────────────────────────────────────\n"
        narrow_idle = rule + "> Auto mode: edits & safe commands auto-approved...\n" + rule + "? for shortcuts\n"
        stuck_draft = rule + "> ontext RAM-reclaim restart in this pane...\n" + rule
        modal_screen = rule + "Do you want to proceed?\n1. Yes\n2. No\n" + rule

        for label, post_status, post_screen in (
            ("empty-after-send", "idle", narrow_idle),
            ("already-working", "working", stuck_draft),
            ("modal-visible", "idle", modal_screen),
            ("herdr-entry-missing", None, stuck_draft),
            ("unframed-quote", "idle", "reply\n> quoted text from previous turn\n"),
        ):
            with self.subTest(case=label):
                cg = self._cg("w1:p11")
                procs = {110: proc(comm="agy", argv=["agy"], cgroup=cg, swap_mb=900, rss_mb=500)}
                rd = FakeRamReader(make_meminfo(), procs=procs)
                clock = FakeClock()
                events = []
                state = {"launched": False, "prompted": False}

                def sleep_rec(dt):
                    events.append(("sleep", dt))
                    clock.sleep(dt)

                def on_kill(pid, sig):
                    rd._procs.pop(pid, None)

                def fake_run(argv, **kw):
                    if argv[:3] == ["herdr", "agent", "list"]:
                        if state["prompted"] and post_status is None:
                            agents = []
                        else:
                            st = post_status if state["prompted"] else "idle"
                            agents = [{"pane_id": "w1:p11", "agent": "agy", "agent_status": st}]
                        return subprocess.CompletedProcess(
                            argv, 0,
                            stdout=json.dumps({"result": {"agents": agents}}),
                            stderr="",
                        )
                    if argv[:3] == ["herdr", "pane", "list"]:
                        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"result": {"panes": []}}), stderr="")
                    if argv[:3] == ["herdr", "pane", "read"]:
                        scr = post_screen if state["prompted"] else narrow_idle
                        return subprocess.CompletedProcess(argv, 0, stdout=scr, stderr="")
                    if argv[:3] == ["herdr", "pane", "run"]:
                        state["launched"] = True
                        rd._procs[111] = proc(comm="agy", argv=["agy"], cgroup=cg, swap_mb=0, rss_mb=150)
                        events.append(("launch",))
                        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
                    if argv[:3] == ["herdr", "agent", "prompt"]:
                        state["prompted"] = True
                        events.append(("prompt",))
                        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
                    if argv[:3] == ["herdr", "pane", "send-keys"]:
                        events.append(("send-keys", tuple(argv[3:])))
                        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
                    raise AssertionError(f"unexpected command: {argv}")

                deps = ar.RestartDeps(reader=rd, run=fake_run, killer=on_kill, sleep=sleep_rec, clock=clock.now, environ={})
                res = ar.run_restart(self.m, "wsl", panes=["w1:p11"], until_open=False, dry_run=False, force=False,
                                     prompt_override="hello", deps=deps)
                self.assertEqual(res["_exit"], 0, res)
                self.assertEqual(res["restarted"][0]["status"], "restarted")
                self.assertTrue(res["restarted"][0]["prompt_sent"])
                self.assertNotIn("enter_retried", res["restarted"][0])
                prompt_idx = events.index(("prompt",))
                self.assertEqual(events[prompt_idx - 1], ("sleep", ar.READY_SETTLE_S))
                self.assertEqual(events[prompt_idx + 1], ("sleep", ar.SUBMIT_VERIFY_S))
                self.assertFalse(any(e[0] == "send-keys" for e in events), events)

    def test_post_send_verification_retries_enter_once_and_reports_stuck_or_key_error(self):
        rule = "────────────────────────────────────────────────────\n"
        idle_screen = rule + "> Auto mode: edits & safe commands auto-approved...\n" + rule
        stuck_screen = rule + "> ontext RAM-reclaim restart in this pane...\n" + rule

        for label, clear_after_enter, key_rc, expect_status, expect_sent, expect_err_substr in (
            ("clears-on-enter", True, 0, "restarted", True, None),
            ("still-stuck", False, 0, "partial", False, "remained unsubmitted"),
            ("send-keys-fails", False, 1, "partial", False, "Enter retry failed"),
        ):
            with self.subTest(case=label):
                cg = self._cg("w1:p12")
                procs = {120: proc(comm="agy", argv=["agy"], cgroup=cg, swap_mb=900, rss_mb=500)}
                rd = FakeRamReader(make_meminfo(), procs=procs)
                clock = FakeClock()
                send_keys_calls = []
                state = {"prompted": False, "entered": False}

                def on_kill(pid, sig):
                    rd._procs.pop(pid, None)

                def fake_run(argv, **kw):
                    if argv[:3] == ["herdr", "agent", "list"]:
                        st = "working" if (state["entered"] and clear_after_enter) else "idle"
                        return subprocess.CompletedProcess(
                            argv, 0,
                            stdout=json.dumps({"result": {"agents": [{"pane_id": "w1:p12", "agent": "agy", "agent_status": st}]}}),
                            stderr="",
                        )
                    if argv[:3] == ["herdr", "pane", "list"]:
                        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"result": {"panes": []}}), stderr="")
                    if argv[:3] == ["herdr", "pane", "read"]:
                        if state["entered"] and clear_after_enter:
                            scr = idle_screen
                        elif state["prompted"]:
                            scr = stuck_screen
                        else:
                            scr = idle_screen
                        return subprocess.CompletedProcess(argv, 0, stdout=scr, stderr="")
                    if argv[:3] == ["herdr", "pane", "run"]:
                        rd._procs[121] = proc(comm="agy", argv=["agy"], cgroup=cg, swap_mb=0, rss_mb=150)
                        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
                    if argv[:3] == ["herdr", "agent", "prompt"]:
                        state["prompted"] = True
                        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
                    if argv[:3] == ["herdr", "pane", "send-keys"]:
                        send_keys_calls.append(list(argv))
                        if key_rc == 0:
                            state["entered"] = True
                        return subprocess.CompletedProcess(argv, key_rc, stdout="", stderr="keys err" if key_rc else "")
                    raise AssertionError(f"unexpected command: {argv}")

                deps = ar.RestartDeps(reader=rd, run=fake_run, killer=on_kill, sleep=clock.sleep, clock=clock.now, environ={})
                res = ar.run_restart(self.m, "wsl", panes=["w1:p12"], until_open=False, dry_run=False, force=False,
                                     prompt_override="hello", deps=deps)
                r = res["restarted"][0]
                self.assertEqual(send_keys_calls, [["herdr", "pane", "send-keys", "w1:p12", "enter"]])
                self.assertEqual(r["status"], expect_status)
                self.assertEqual(r["prompt_sent"], expect_sent)
                self.assertTrue(r["enter_retried"])
                if expect_err_substr is None:
                    self.assertEqual(res["_exit"], 0, res)
                    self.assertNotIn("prompt_error", r)
                else:
                    self.assertEqual(res["_exit"], 1, res)
                    self.assertIn(expect_err_substr, r["prompt_error"])

    def test_until_open_refreshes_herdr_state_between_panes(self):
        procs = {
            10: proc(comm="agy", argv=["agy"], cgroup=self._cg("w1:p1"), swap_mb=2000, rss_mb=500),
            20: proc(comm="agy", argv=["agy"], cgroup=self._cg("w1:p2"), swap_mb=1500, rss_mb=500),
        }
        rd = FakeRamReader(make_meminfo(mem_total_gb=32, mem_avail_gb=8, swap_total_gb=16, swap_free_gb=8), procs=procs)
        clock = FakeClock()
        p2_busy = {"flag": False}

        def agents_fn(launched_done):
            return [
                {"pane_id": "w1:p1", "agent": "agy", "agent_status": "idle"},
                {"pane_id": "w1:p2", "agent": "agy", "agent_status": "working" if p2_busy["flag"] else "idle"},
            ]

        def on_kill(pid, sig):
            rd._procs.pop(pid, None)
            # While p1 restarts, p2 starts working!
            p2_busy["flag"] = True

        def on_launch():
            rd._procs[100] = proc(comm="agy", argv=["agy"], cgroup=self._cg("w1:p1"), swap_mb=0, rss_mb=100)

        run, _ = self._make_run({}, agents_fn=agents_fn, on_launch=on_launch)
        deps = ar.RestartDeps(reader=rd, run=run, killer=on_kill, sleep=clock.sleep, clock=clock.now, environ={})
        res = ar.run_restart(self.m, "wsl", panes=[], until_open=True, dry_run=False, force=False,
                             prompt_override=None, deps=deps)
        self.assertEqual([r["pane"] for r in res["restarted"]], ["w1:p1"])
        self.assertEqual([r["pane"] for r in res["skipped"]], ["w1:p2"])

    def test_until_open_stops_immediately_on_error_and_refreshes_after(self):
        procs = {
            10: proc(comm="agy", argv=["agy"], cgroup=self._cg("w1:p1"), swap_mb=2000, rss_mb=500),
            20: proc(comm="agy", argv=["agy"], cgroup=self._cg("w1:p2"), swap_mb=1500, rss_mb=500),
        }
        rd = FakeRamReader(make_meminfo(mem_total_gb=32, mem_avail_gb=8, swap_total_gb=16, swap_free_gb=8), procs=procs)
        clock = FakeClock()
        agents = {
            "w1:p1": {"pane_id": "w1:p1", "agent": "agy", "agent_status": "idle"},
            "w1:p2": {"pane_id": "w1:p2", "agent": "agy", "agent_status": "idle"},
        }
        killed = []

        def on_kill(pid, sig):
            killed.append(pid)
            rd._procs.pop(pid, None)
            # Memory improves after p1 dies even though launch fails -> `after` must reflect it.
            rd._meminfo = make_meminfo(mem_total_gb=32, mem_avail_gb=10, swap_total_gb=16, swap_free_gb=12)

        run, calls = self._make_run(agents, launch_rc=1)
        deps = ar.RestartDeps(reader=rd, run=run, killer=on_kill, sleep=clock.sleep, clock=clock.now, environ={})
        res = ar.run_restart(self.m, "wsl", panes=[], until_open=True, dry_run=False, force=False,
                             prompt_override=None, deps=deps)
        self.assertEqual(res["_exit"], 1)
        self.assertEqual(res["status"], "error")
        self.assertEqual([e["pane"] for e in res["errors"]], ["w1:p1"])
        self.assertEqual(killed, [10])
        self.assertIn(20, rd._procs)
        run_calls = [c for c in calls if c[:3] == ["herdr", "pane", "run"]]
        self.assertEqual([c[3] for c in run_calls], ["w1:p1"])
        self.assertNotEqual(res["after"]["host"]["swap_used_mb"], res["before"]["host"]["swap_used_mb"])
        self.assertTrue(res["gate_opened"])

    def test_restart_aborts_if_argv_vanishes(self):
        cg = self._cg("w1:p10")
        procs = {100: proc(comm="claude", argv=["claude"], cgroup=cg, swap_mb=500, rss_mb=300)}
        rd = FakeRamReader(make_meminfo(), procs=procs)
        agents = {"w1:p10": {"pane_id": "w1:p10", "agent": "claude", "agent_status": "idle"}}
        run, _ = self._make_run(agents)
        deps = ar.RestartDeps(reader=rd, run=run, killer=mock.Mock(), environ={})
        pane_row = {"pane": "w1:p10", "pid": 100, "kind": "claude", "swap_mb": 500.0, "rss_mb": 300.0, "state": "idle"}
        calls = {"n": 0}
        orig_argv = rd.argv

        def disappearing_argv(pid):
            calls["n"] += 1
            return orig_argv(pid) if calls["n"] == 1 else None

        rd.argv = disappearing_argv
        out = ar.restart_one_pane("w1:p10", pane_row, agents, {}, self.m, "wsl",
                                  dry_run=False, force=False, prompt_override=None, timeout_s=5.0, deps=deps)
        self.assertEqual(out["status"], "error")
        self.assertIn("cmdline", out["error"])
        deps.killer.assert_not_called()

    def test_render_until_open_error_prints_after_and_not_no_safe_candidates(self):
        snap_before = {
            "host": {"swap_used_mb": 8192.0, "swap_total_mb": 16384.0, "swap_used_pct": 50.0, "mem_available_mb": 8192.0},
            "gate": {"normal": {"status": "BLOCKED"}},
        }
        snap_after = {
            "host": {"swap_used_mb": 6144.0, "swap_total_mb": 16384.0, "swap_used_pct": 37.5, "mem_available_mb": 9216.0},
            "gate": {"normal": {"status": "BLOCKED"}},
        }
        err_result = {
            "status": "error",
            "mode": "until-open",
            "dry_run": False,
            "before": snap_before,
            "after": snap_after,
            "restarted": [],
            "planned": [],
            "skipped": [],
            "errors": [{"pane": "w1:p1", "status": "error", "error": "timed out"}],
            "gate_opened": False,
        }
        text = ar.render(err_result)
        self.assertIn("error w1:p1: timed out", text)
        self.assertIn("After:  swap 6,144.0/16,384.0 MB (37.5%)", text)
        self.assertNotIn("No safe candidates remain", text)

        # Even if `after` is missing on an error result, do not falsely say no safe candidates remain.
        no_after = {**err_result, "after": None}
        text_no_after = ar.render(no_after)
        self.assertNotIn("After:", text_no_after)
        self.assertNotIn("No safe candidates remain", text_no_after)

        # Genuine exhaustion (no errors) still reports no safe candidates remain.
        exhausted = {**err_result, "status": "exhausted", "errors": []}
        self.assertIn("No safe candidates remain", ar.render(exhausted))

    def test_render_partial_prompt_failure(self):
        snap = {
            "host": {"swap_used_mb": 4096.0, "swap_total_mb": 16384.0, "swap_used_pct": 25.0, "mem_available_mb": 12288.0},
            "gate": {"normal": {"status": "OPEN"}},
        }
        partial = {
            "pane": "w1:p12",
            "status": "partial",
            "kind": "agy",
            "old_pid": 120,
            "new_pid": 121,
            "old_swap_mb": 900.0,
            "old_rss_mb": 500.0,
            "old_session_id": "old-sid",
            "prompt_sent": False,
            "enter_retried": True,
            "prompt_error": "prompt remained unsubmitted in composer after pressing Enter",
        }
        result = {
            "status": "error",
            "mode": "explicit",
            "dry_run": False,
            "before": snap,
            "after": snap,
            "restarted": [partial],
            "planned": [],
            "skipped": [],
            "errors": [partial],
            "gate_opened": True,
        }
        text = ar.render(result)
        self.assertIn("restarted w1:p12", text)
        self.assertIn("prompt FAILED: prompt remained unsubmitted in composer after pressing Enter", text)
        self.assertNotIn("error w1:p12:", text)

    def test_requires_pane_or_until_open(self):
        with self.assertRaises(Usage):
            ar.run_restart(self.m, "wsl", panes=[], until_open=False, dry_run=False, force=False,
                           prompt_override=None, deps=ar.RestartDeps())


if __name__ == "__main__":
    unittest.main()
