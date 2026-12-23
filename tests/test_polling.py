import json
import unittest

from stile.guard import hook, polling
from tests.test_hook import Base, M, P, hook_json

REFUSED = [
    "sleep 60; cat out.log",
    "sleep 280",
    "sleep 2m && tail log",
    "sleep infinity",
    "until [ -f done ]; do sleep 10; done; cat done",
    "while pgrep -f build >/dev/null; do sleep 5; done",
    "for i in $(seq 1 30); do grep -q ok log && break; sleep 10; done",
    "for i in 1 2 3 4 5 6 7; do curl x && break; sleep 10; done",
    "for f in *.txt; do sleep 1; done",
    "for i in $(seq $N); do sleep 1; done",
    "for i in 1 2 3; do sleep $T; done",
    "for ((i=0;i<3;i++)); do sleep 1; done",
    "for a in 1 2; do for b in 1 2; do sleep 1; done; done",
    "while true; do sleep 1; done",
    "i=0; until [ $i -gt 3 ]; do sleep 1; i=$((i+1)); done",
    "sleep 100 # wait",
    "timeout 300 sleep 100",
    "time sleep 100",
    "sudo sleep 100",
    "env FOO=1 sleep 100",
    "nohup sleep 100",
    "until [ -f D:\\x\\done ]; do\r\n  sleep 5\r\ndone",
    "cd /tmp; n=0; until grep -q X f || [ $n -gt 5 ]; do sleep 2; n=$((n+1)); done",
    "(while true; do\n  sleep 1\ndone)",
    "Start-Sleep -Seconds 90",
    "Start-Sleep 120",
    "while (-not (Test-Path done.txt)) { Start-Sleep -Seconds 5 }",
    "for ($i=0; $i -lt 9; $i++) { Start-Sleep 2 }",
    "foreach ($x in 1..3) { Start-Sleep 1 }",
]
ALLOWED = [
    "for i in 1 2 3; do gh api x && break; sleep 5; done",
    "for i in {1..5}; do test -f f && break; sleep 2; done",
    "for i in $(seq 5); do test -f f && break; sleep 3; done",
    "for i in $(seq 1 4); do test -f f && break; sleep 10; done",
    "for h in a b c; do ping $h; sleep 1; done",
    "for f in *.txt; do sleep.sh $f; done",
    "for f in a b; do sleep-until-ready $f; done",
    "cd D:\\for\\sleep; dir",
    "C:\\x\\sleep.exe 100",
    "cat > w.sh <<'EOF'\r\nuntil [ -f done ]; do sleep 5; done\r\nEOF\r\nchmod +x w.sh",
    "cat <<EOF > x.sh\r\nsleep 120\r\nEOF\r\n",
    "sleep 1; ls",
    "sleep 30 && cat log",
    "sleep 0.5",
    "sleep 59",
    "for f in *.txt; do wc -l $f; done",
    "sleep 3; for f in a b; do echo $f; done",
    "for d in a b; do touch $d; done; sleep 2",
    "echo 'while true; do sleep 1; done' > poll.sh",
    'echo "sleep 300" >> notes.txt',
    "cat > wait.sh <<'EOF'\nuntil [ -f done ]; do sleep 5; done\nEOF\nchmod +x wait.sh",
    "cat <<EOF > x.sh\nsleep 120\nEOF",
    "# sleep 300 later\nls",
    "grep sleep notes.txt",
    "stile run --class normal -- make test",
    "gh pr checks 12 --watch --fail-fast",
    "sleep",
    "sleep $T",
    "Start-Sleep -Milliseconds 500",
    "Set-Content w.ps1 @'\nwhile ($true) { Start-Sleep 5 }\n'@",
    "",
    "while read l; do echo $l; done < f",
]


class PollingTextTest(unittest.TestCase):
    def test_refused(self):
        for c in REFUSED:
            self.assertTrue(polling.polls(c), c)

    def test_allowed(self):
        for c in ALLOWED:
            self.assertFalse(polling.polls(c), c)

    def test_fails_open_on_garbage(self):
        for c in ("while", "until ; do", "'unterminated sleep 100", "sleep 1e9x", "\x00sleep"):
            polling.polls(c)  # must not raise


class PollingHookTest(Base):
    def run_hook(self, command, tool="Bash", background=None):
        data = json.loads(hook_json(command, tool))
        if background is not None:
            data["tool_input"]["run_in_background"] = background
        return hook.pre_tool_use(json.dumps(data), m=M, p=P, paths=self.paths, now=1000.0)

    def test_foreground_poll_is_denied_with_the_way_out(self):
        self.set_block()
        out, code = self.run_hook("until [ -f done ]; do sleep 10; done")
        self.assertEqual(code, 0)
        obj = json.loads(out)["hookSpecificOutput"]
        self.assertEqual(obj["permissionDecision"], "deny")
        reason = obj["permissionDecisionReason"]
        self.assertIn("run_in_background", reason)
        self.assertIn("end your turn", reason)

    def test_long_sleep_denied_in_powershell_too(self):
        self.set_block()
        out, _ = self.run_hook("Start-Sleep -Seconds 120", tool="PowerShell")
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_background_poll_is_allowed(self):
        self.assertEqual(self.run_hook("until [ -f done ]; do sleep 10; done", background=True), ("", 0))
        self.assertEqual(self.run_hook("sleep 300; cat log", background=True), ("", 0))

    def test_message_says_not_a_blocker_and_to_start_it_in_the_background(self):
        m = polling.MESSAGE
        self.assertIn("[G-POLL] Not a blocker", m)
        self.assertIn("run_in_background", m)
        self.assertIn("not `&` or `nohup`", m)
        self.assertIn("`stile run ...`", m)
        self.assertIn("`gh pr checks <n> --watch`", m)

    def test_warn_mode_warns_and_both_modes_record_the_event(self):
        self.set_warn()
        out, code = self.run_hook("sleep 300")
        obj = json.loads(out)
        self.assertEqual(code, 0)
        self.assertIn("G-POLL", obj["systemMessage"])
        self.assertIn("blocked after the warn period", obj["systemMessage"])
        self.set_block()
        self.run_hook("sleep 300")
        rows = [e for e in hook._events(self.paths) if e["rule"] == "G-POLL"]
        self.assertEqual([e["action"] for e in rows], ["warn", "block"])
        self.assertEqual(rows[0]["command"], "sleep 300")

    def test_crlf_command_and_windows_paths_through_the_hook(self):
        self.set_block()
        self.assertEqual(self.run_hook("cat > w.sh <<'EOF'\r\nsleep 300\r\nEOF\r\n"), ("", 0))
        out, _ = self.run_hook("cd D:\\repos\\x\r\nuntil [ -f d ]; do sleep 5; done\r\n")
        self.assertIn("deny", out)
        out, _ = self.run_hook("Start-Sleep -Seconds 90", tool="PowerShell")
        self.assertIn("deny", out)

    def test_background_false_is_still_denied(self):
        self.set_block()
        out, _ = self.run_hook("sleep 300", background=False)
        self.assertIn("deny", out)

    def test_short_sleep_and_scripts_pass(self):
        self.assertEqual(self.run_hook("sleep 2; ls"), ("", 0))
        self.assertEqual(self.run_hook("echo 'sleep 600' > w.sh"), ("", 0))


if __name__ == "__main__":
    unittest.main()
