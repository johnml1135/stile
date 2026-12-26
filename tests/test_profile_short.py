import unittest
from unittest import mock

from stile import profile
from stile.profile import GuardState
from tests.test_profile import FREE_GB, GIB, NOTICE, NOW, Usage, example_machine, free

DIRECT_NOTE = "tool fixes: commit to main, push origin, then run the installer so every session uses it"


def short(p, **kw):
    with mock.patch.object(profile, "__version__", "3f2a9c1"):
        return profile.render_short(example_machine(), p, notice=kw.pop("notice", None), guard=GuardState("warn"),
                                    now=NOW, free_gb=kw.pop("free_gb", free), **kw)


class ShortProfileTest(unittest.TestCase):
    def test_at_most_450_words_on_both_placements(self):
        for p in ("windows", "wsl"):
            for notice in (None, NOTICE):
                words = len(short(p, notice=notice).split())
                self.assertLessEqual(words, 450, (p, words))
                self.assertGreater(words, 100)

    def test_keeps_placement_roots_worktree_landing_run_and_trouble(self):
        for p, root in (("windows", "D:\\repos"), ("wsl", "/home/you/work")):
            text = short(p)
            for needle in (f"You are on **{p}**", "off limits", root, "stile worktree new <repo> <branch>",
                           "stile worktree remove <path>", "`stile run --class <urgent|normal|background> -- <cmd>`",
                           "`stile heal`", "`stile doctor", "`stile profile`", "`direct` (", "`pr` ("):
                self.assertIn(needle, text, (p, needle))

    def test_drops_the_long_explanations(self):
        for p in ("windows", "wsl"):
            text = short(p)
            for gone in ("updater", "earlyoom", "drop_caches", "Queue work as GitHub Issues", "measured now", "412 GB",
                         "| repo |"):
                self.assertNotIn(gone, text)
        self.assertNotIn("$", short("wsl"))

    def test_repo_note_only_for_the_repo_the_session_is_in(self):
        self.assertIn("- example-direct: " + DIRECT_NOTE, short("wsl", cwd="/home/you/work/example-direct.worktrees/x"))
        self.assertIn("- example-direct: " + DIRECT_NOTE, short("wsl", cwd="/home/you/work/example-direct"))
        other_repo = short("wsl", cwd="/home/you/work/example-lib.worktrees/x")
        self.assertNotIn(DIRECT_NOTE, other_repo)
        self.assertNotIn("PRs only: push branch", short("wsl", cwd="/home/you/work/example-direct"))
        self.assertIn("PRs only: push branch", short("wsl", cwd="/home/you/work/example-vendor/sub"))

    def test_without_a_working_directory_the_repos_with_notes_are_named(self):
        for cwd in (None, "", "/elsewhere", "/home/you/work"):
            text = short("wsl", cwd=cwd)
            self.assertNotIn(DIRECT_NOTE, text)
            self.assertIn("Repos with notes (read before landing): example-vendor, example-direct, example-tool, "
                          "example-rig;", text)

    def test_repos_with_their_own_landing_note_are_starred_from_the_machine_file(self):
        text = short("wsl")
        self.assertIn("`pr` (example-lib, example-ui, example-vendor*)", text)
        self.assertIn("`direct` (example-direct*, example-tool*)", text)
        self.assertIn("* has its own landing rule: see its note or `stile profile`.", text)
        self.assertNotIn("example-lib*", text)
        import dataclasses
        m = example_machine()
        plain = dataclasses.replace(m, repos=tuple(dataclasses.replace(r, note="") for r in m.repos))
        with mock.patch.object(profile, "__version__", "x"):
            bare = profile.render_short(plain, "wsl", notice=None, guard=GuardState("warn"), now=NOW, free_gb=free)
        self.assertNotRegex(bare, r"[\w-]\*[,)]")
        self.assertNotIn("has its own landing rule", bare)
        self.assertNotIn("Repos with notes", bare)

    def test_the_kill_rule_is_always_shown(self):
        for p in ("windows", "wsl"):
            for kw in ({}, {"cwd": "/home/you/work"}, {"source": "compact"}):
                text = short(p, **kw)
                self.assertIn("plain `kill` except for PIDs you started", text, (p, kw))

    def test_windows_paths_match_case_and_separator_insensitively(self):
        for cwd in ("D:\\repos\\example-direct", "d:/repos/Example-Direct.worktrees/b", "D:\\repos\\example-direct\\sub\\x"):
            self.assertIn(DIRECT_NOTE, short("windows", cwd=cwd), cwd)
        self.assertNotIn(DIRECT_NOTE, short("windows", cwd="D:\\repos\\example-directory"))

    def test_disk_shown_only_below_the_warning_level(self):
        self.assertNotIn("Low disk", short("wsl"))
        low = lambda path: Usage(1000 * GIB, 0, 3 * GIB)
        text = short("wsl", free_gb=low)
        self.assertIn("Low disk: ", text)
        self.assertIn("3 GB free", text)

    def test_disk_failure_is_silent(self):
        def boom(path):
            raise OSError("gone")
        self.assertNotIn("Low disk", short("wsl", free_gb=boom))

    def test_compact_keeps_only_a_few_lines(self):
        for p in ("windows", "wsl"):
            text = short(p, source="compact", notice=NOTICE)
            self.assertLessEqual(len(text.splitlines()), 7)
            self.assertLessEqual(len(text.split()), 200)
            self.assertIn("stile worktree new", text)
            self.assertIn("stile run --class", text)
            self.assertIn("Landing rules per repo: `stile profile`", text)
            self.assertIn("`STILE_ALLOW` (owner only)", text)
            self.assertNotIn("## Landing", text)

    def test_notice_and_heal_note_survive(self):
        text = short("wsl", notice=NOTICE, heal_problems=2)
        self.assertIn("**Notice (until 14:30):**", text)
        self.assertIn("**stile heal:** 2 problem(s)", text)

    def test_pr_style_splits_landing_and_highlights_current_repo(self):
        import dataclasses
        m = example_machine()
        styles = {"example-lib": "batch", "example-vendor": "single"}
        styled = dataclasses.replace(
            m, repos=tuple(dataclasses.replace(r, pr_style=styles[r.name]) if r.name in styles else r for r in m.repos)
        )
        with mock.patch.object(profile, "__version__", "3f2a9c1"):
            text = profile.render_short(styled, "wsl", notice=None, guard=GuardState("warn"), now=NOW, free_gb=free)
            in_batch = profile.render_short(styled, "wsl", notice=None, guard=GuardState("warn"), now=NOW, free_gb=free,
                                            cwd="/home/you/work/example-lib.worktrees/feat")
            in_single = profile.render_short(styled, "wsl", notice=None, guard=GuardState("warn"), now=NOW, free_gb=free,
                                             cwd="/home/you/work/example-vendor/sub")
            in_plain = profile.render_short(styled, "wsl", notice=None, guard=GuardState("warn"), now=NOW, free_gb=free,
                                            cwd="/home/you/work/example-ui")
            with_notice = profile.render_short(styled, "wsl", notice=NOTICE, guard=GuardState("warn"), now=NOW,
                                               free_gb=free, cwd="/home/you/work/example-lib.worktrees/feat")
        for out in (text, in_batch, in_single, in_plain, with_notice):
            self.assertIn("`pr (sole-maintainer — batch train PRs)` (example-lib):", out)
            self.assertIn("`pr (upstream — single-topic)` (example-vendor*):", out)
            self.assertIn("`pr` (example-ui):", out)
            self.assertLessEqual(len(out.split()), 450, len(out.split()))
        self.assertNotIn("Current repo `", text)
        self.assertNotIn("Current repo `", in_plain)
        self.assertIn("- **Current repo `example-lib`:** sole-maintainer (batch) — default to combined train PRs.",
                      in_batch)
        self.assertIn("- **Current repo `example-vendor`:** upstream (single) — stay single-topic.", in_single)
        # worst-case realistic 300-char note + notice + heal + low disk stays <= 450 words
        max_note = ("Always run focused unit tests first, keep commits scoped to one concern, follow repo "
                    "AGENTS.md conventions, coordinate with the lead before changing shared interfaces, "
                    "update docs when behavior changes, check open PRs for overlap, never force-push "
                    "shared branches, and verify CI passes before asking.")[:300]
        self.assertEqual(len(max_note), 300)
        low = lambda path: Usage(1000 * GIB, 0, 3 * GIB)
        heavy = dataclasses.replace(
            styled,
            repos=tuple(dataclasses.replace(r, note=max_note) if r.name == "example-lib" else r for r in styled.repos),
        )
        with mock.patch.object(profile, "__version__", "3f2a9c1"):
            worst = profile.render_short(heavy, "wsl", notice=NOTICE, guard=GuardState("warn"), now=NOW, free_gb=low,
                                         heal_problems=2, cwd="/home/you/work/example-lib.worktrees/feat")
        self.assertLessEqual(len(worst.split()), 450, len(worst.split()))
        # when all pr repos have a style, no plain `pr` line is emitted
        only_styled = dataclasses.replace(
            m, repos=tuple(r for r in styled.repos if r.name in styles)
        )
        with mock.patch.object(profile, "__version__", "3f2a9c1"):
            out = profile.render_short(only_styled, "wsl", notice=None, guard=GuardState("warn"), now=NOW, free_gb=free)
        self.assertNotIn("- `pr` (", out)
        self.assertIn("`pr (sole-maintainer — batch train PRs)` (example-lib):", out)
        self.assertIn("`pr (upstream — single-topic)` (example-vendor*):", out)

    def test_the_full_profile_is_still_there(self):
        full = profile.render_profile(example_machine(), "wsl", notice=None, guard=GuardState("warn"), now=NOW, free_gb=free)
        self.assertGreater(len(full.split()), 1000)
        self.assertIn("earlyoom", full)


if __name__ == "__main__":
    unittest.main()
