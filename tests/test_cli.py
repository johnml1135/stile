import contextlib
import io
import json
import unittest
from unittest import mock

from stile import __version__, cli
from stile.errors import Refused
from tests.fixtures import machine_from_raw, min_raw


class CliTest(unittest.TestCase):
    def setUp(self):
        self.m = machine_from_raw(min_raw())
        for patch in (mock.patch("stile.cli.detect", return_value="windows"),
                      mock.patch("stile.cli.load", return_value=self.m)):
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(self._unregister)
        self.registered = []

    def _unregister(self):
        for name in self.registered:
            cli.COMMANDS.pop(name, None)
            cli._CONFIGURE.pop(name, None)
            cli._HELP.pop(name, None)
            cli._DESCRIPTION.pop(name, None)
            cli._READ_ONLY.discard(name)

    def register(self, name, handler, configure=None, **kw):
        self.registered.append(name)
        cli.register(name, configure or (lambda sub: None), handler, **kw)

    def run_main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_json_has_common_keys(self):
        self.register("t-ok", lambda m, p, a: {"value": 7})
        code, out, _ = self.run_main("t-ok", "--json")
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload, {"ok": True, "placement": "windows", "stile": __version__, "value": 7})
        self.assertEqual(out.count("\n"), 1)

    def test_handler_receives_machine_placement_and_namespace(self):
        seen = []
        def configure(sub):
            sub.add_argument("--n", type=int, default=0)
        self.register("t-args", lambda m, p, a: seen.append((m, p, a.n)) or {}, configure)
        self.run_main("t-args", "--n", "3")
        self.assertEqual(seen, [(self.m, "windows", 3)])

    def test_human_output(self):
        self.register("t-text", lambda m, p, a: {"text": "hello\n"})
        code, out, _ = self.run_main("t-text")
        self.assertEqual((code, out), (0, "hello\n"))

    def test_nested_command_names(self):
        self.register("t-group one", lambda m, p, a: {"which": "one"})
        self.register("t-group two", lambda m, p, a: {"which": "two"})
        self.assertEqual(json.loads(self.run_main("t-group", "two", "--json")[1])["which"], "two")

    def test_error_maps_to_exit_and_kind(self):
        def boom(m, p, a):
            raise Refused("dirty worktree")
        self.register("t-refuse", boom)
        code, out, err = self.run_main("t-refuse", "--json")
        self.assertEqual(code, 1)
        payload = json.loads(out)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"], {"kind": "refused", "message": "dirty worktree"})
        self.assertEqual((payload["placement"], payload["stile"]), ("windows", __version__))
        code, out, err = self.run_main("t-refuse")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("dirty worktree", err)

    def test_internal_error_is_exit_6(self):
        def boom(m, p, a):
            raise RuntimeError("oops")
        self.register("t-bug", boom)
        code, out, _ = self.run_main("t-bug", "--json")
        self.assertEqual(code, 6)
        self.assertEqual(json.loads(out)["error"]["kind"], "internal")

    def test_usage_exit_2(self):
        code, out, err = self.run_main("--bogus")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("--bogus", err)
        code, out, _ = self.run_main("--bogus", "--json")
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out)["error"]["kind"], "usage")
        self.assertEqual(self.run_main("no-such-command")[0], 2)

    def test_machine_error_exit_3(self):
        from stile.errors import MachineError
        self.register("t-ok", lambda m, p, a: {})
        with mock.patch("stile.cli.load", side_effect=MachineError("x.toml", "schema", "must be 1")):
            code, out, _ = self.run_main("t-ok", "--json")
        self.assertEqual(code, 3)
        payload = json.loads(out)
        self.assertEqual(payload["error"]["kind"], "machine")
        self.assertEqual(payload["placement"], "windows")

    def test_exit_override_and_raw_outputs(self):
        self.register("t-ten", lambda m, p, a: {"start": False, "_exit": 10})
        code, out, _ = self.run_main("t-ten", "--json")
        self.assertEqual(code, 10)
        self.assertNotIn("_exit", json.loads(out))
        self.register("hook t-raw", lambda m, p, a: {"decision": "allow"})
        code, out, _ = self.run_main("hook", "t-raw")
        self.assertEqual(json.loads(out), {"decision": "allow"})

    def test_read_only_placement_relays_other_json_unchanged(self):
        self.register("t-ro", lambda m, p, a: {"local": True}, read_only=True)
        calls = []
        def fake(argv):
            calls.append(argv)
            return {"x": 1}
        with mock.patch("stile.cli.run_other", fake):
            code, out, _ = self.run_main("t-ro", "--placement", "wsl", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {"x": 1})
        self.assertEqual(calls, [["wsl.exe", "-d", "Ubuntu", "--exec", "/usr/local/bin/stile",
                                  "t-ro", "--placement", "wsl", "--json"]])
        # naming the current placement runs locally
        code, out, _ = self.run_main("t-ro", "--placement", "windows", "--json")
        self.assertEqual(json.loads(out)["local"], True)

    def test_relay_other_appends_json_and_rejects_bad_output(self):
        got = []
        result = cli.relay_other(self.m, "windows", ["t-ro", "--placement", "wsl"],
                                 runner=lambda argv: got.append(argv) or {"x": 1})
        self.assertEqual(result, {"x": 1})
        self.assertEqual(got[0][-2:], ["wsl", "--json"])
        self.assertEqual(got[0][:5], ["wsl.exe", "-d", "Ubuntu", "--exec", "/usr/local/bin/stile"])

    def test_state_changing_commands_have_no_placement_option(self):
        self.register("t-write", lambda m, p, a: {})
        self.assertEqual(self.run_main("t-write", "--placement", "wsl")[0], 2)


    def test_profile_hook_is_raw_and_errors_print_empty_object_exit_0(self):
        def configure(sub):
            sub.add_argument("--hook", action="store_true")
        self.register("t-prof", lambda m, p, a: {"hookSpecificOutput": {"x": 1}}, configure)
        code, out, _ = self.run_main("t-prof", "--hook", "--json")
        self.assertEqual((code, json.loads(out)), (0, {"hookSpecificOutput": {"x": 1}}))

        def boom(m, p, a):
            raise Refused("no")
        self.register("t-prof2", boom, configure)
        code, out, _ = self.run_main("t-prof2", "--hook")
        self.assertEqual((code, json.loads(out)), (0, {}))
        self.register("hook t-boom", boom)
        code, out, _ = self.run_main("hook", "t-boom")
        self.assertEqual((code, json.loads(out)), (0, {}))

    def test_relay_keeps_the_other_sides_exit_code(self):
        self.register("t-ro", lambda m, p, a: {}, read_only=True)
        fake = lambda argv: cli.Relayed({"start": False}, exit_code=10)
        with mock.patch("stile.cli.run_other", fake):
            code, out, _ = self.run_main("t-ro", "--placement", "wsl", "--json")
        self.assertEqual((code, json.loads(out)), (10, {"start": False}))
        proc = mock.Mock(returncode=10, stdout='{"start": false}', stderr="")
        with mock.patch("subprocess.run", return_value=proc):
            self.assertEqual(cli.run_other(["x"]).exit_code, 10)

    def test_stdout_is_utf8(self):
        self.register("t-text", lambda m, p, a: {"text": "arrow →\n"})
        raw = io.BytesIO()
        stream = io.TextIOWrapper(raw, encoding="cp1252", newline="\n")
        with contextlib.redirect_stdout(stream):
            self.assertEqual(cli.main(["t-text"]), 0)
            stream.flush()
        self.assertEqual(raw.getvalue(), "arrow →\n".encode("utf-8"))


class RunOtherTest(unittest.TestCase):
    def test_unparseable_output_is_unreachable(self):
        from stile.errors import Unreachable
        fake = mock.Mock(returncode=0, stdout="not json", stderr="")
        with mock.patch("subprocess.run", return_value=fake):
            with self.assertRaises(Unreachable):
                cli.run_other(["x"])
        with mock.patch("subprocess.run", side_effect=FileNotFoundError("wsl.exe")):
            with self.assertRaises(Unreachable):
                cli.run_other(["x"])

    def test_json_object_returned(self):
        fake = mock.Mock(returncode=1, stdout='{"ok": false, "error": {"kind": "refused", "message": "m"}}', stderr="")
        with mock.patch("subprocess.run", return_value=fake):
            self.assertFalse(cli.run_other(["x"])["ok"])


class HelpTest(unittest.TestCase):
    HIDDEN = {"bridge-serve", "guard shim", "hook session-start", "hook pre-tool-use", "hook pre-invocation"}

    def test_top_level_help_lists_public_and_hides_internal(self):
        text = cli.build_parser().format_help()
        self.assertNotIn("bridge-serve", text)
        self.assertNotRegex(text, r"(?m)^\s+hook(\s|$)")
        for name in cli.COMMANDS:
            if name in self.HIDDEN:
                continue
            top = name.split()[0]
            self.assertRegex(text, rf"(?m)^\s+{top}\s+\S")

    def test_group_help_lists_subcommands_and_hides_shim(self):
        groups = {name.split()[0] for name in cli.COMMANDS if " " in name} - {"hook"}
        self.assertEqual(groups, set(cli.GROUP_HELP))
        parser = cli.build_parser()
        sub_action = next(a for a in parser._actions if hasattr(a, "choices") and isinstance(a.choices, dict))
        for group, desc in cli.GROUP_HELP.items():
            gtext = sub_action.choices[group].format_help()
            self.assertIn(desc, gtext)
            for name in cli.COMMANDS:
                parts = name.split()
                if parts[0] != group:
                    continue
                if name in self.HIDDEN:
                    self.assertNotRegex(gtext, rf"(?m)^\s+{parts[1]}(\s|$)")
                else:
                    self.assertRegex(gtext, rf"(?m)^\s+{parts[1]}\s+\S")

    def test_visible_leaves_have_description_and_arg_help(self):
        import argparse
        parser = cli.build_parser()

        def walk(p, prefix=""):
            for a in p._actions:
                if isinstance(a, argparse._SubParsersAction):
                    for name, sp in a.choices.items():
                        walk(sp, f"{prefix} {name}".strip())
            if prefix in cli.COMMANDS and prefix not in self.HIDDEN:
                self.assertTrue(p.description, f"{prefix} missing description")
                for a in p._actions:
                    if a.dest == "help":
                        continue
                    self.assertIsNotNone(a.help, f"{prefix}: arg {a.dest!r} missing help")

        walk(parser)

    def test_register_help_and_description_fallback(self):
        name = "t-doc-test"
        cli.register(name, lambda sub: None, lambda m, p, a: {}, help="Short summary.")
        try:
            self.assertIn("Short summary.", cli.build_parser().format_help())
            top = next(a for a in cli.build_parser()._actions if hasattr(a, "choices") and isinstance(a.choices, dict))
            self.assertEqual(top.choices[name].description, "Short summary.")
            cli.register(name, lambda sub: None, lambda m, p, a: {}, help="Short.", description="Longer.")
            top = next(a for a in cli.build_parser()._actions if hasattr(a, "choices") and isinstance(a.choices, dict))
            self.assertEqual(top.choices[name].description, "Longer.")
            cli.register(name, lambda sub: None, lambda m, p, a: {})
            self.assertNotIn(name, cli.build_parser().format_help())
        finally:
            cli.COMMANDS.pop(name, None)
            cli._CONFIGURE.pop(name, None)
            cli._HELP.pop(name, None)
            cli._DESCRIPTION.pop(name, None)
            cli._READ_ONLY.discard(name)


if __name__ == "__main__":
    unittest.main()
