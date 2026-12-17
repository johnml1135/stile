"""stile install copies the shipped skills into the Claude skills folders: idempotent, owned by a marker, and never over
a skill of the owner's own with the same name."""
import os
import shutil
import tempfile
import unittest
from unittest import mock

from stile import install, skills
from stile.doctor import DoctorCtx, check_dx12
from tests.test_install import M, FakeRun, wsl_paths

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class SkillsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.paths = wsl_paths(self.tmp)
        self.names = sorted(skills.shipped())

    def run_step(self, dry=False):
        return install.step_skills(M, "wsl", dry, self.paths, FakeRun())

    def skill_dir(self, i, name):
        return os.path.join(self.paths.claude_skills[i], name)

    def test_the_repo_ships_both_skills_within_150_lines(self):
        self.assertEqual(self.names, ["cleaning-up-worktrees", "operating-stile"])
        for name, files in skills.shipped().items():
            text = files["SKILL.md"].decode()
            self.assertTrue(text.startswith(f"---\nname: {name}\ndescription: "), name)
            self.assertLessEqual(text.count("\n"), 150, name)

    def test_frontmatter_is_strict_yaml_so_every_agent_skills_loader_accepts_it(self):
        # Claude Code is lenient; pi and other Agent Skills loaders parse YAML strictly and drop a skill whose plain
        # scalar holds ": " or " #" (a mapping or a comment there is a YAML error).
        for name, files in skills.shipped().items():
            head = files["SKILL.md"].decode().split("\n---\n", 1)[0].splitlines()[1:]
            for line in head:
                key, _, value = line.partition(": ")
                self.assertTrue(key and value, (name, line))
                if value[:1] not in ("'", '"'):
                    self.assertNotIn(": ", value, (name, key))
                    self.assertNotIn(" #", value, (name, key))

    def test_install_copies_every_skill_into_every_claude_folder_with_a_marker(self):
        res = self.run_step()
        self.assertTrue(res["changed"])
        for i in range(len(self.paths.claude_skills)):
            for name in self.names:
                self.assertTrue(os.path.isfile(os.path.join(self.skill_dir(i, name), "SKILL.md")))
                self.assertTrue(os.path.isfile(os.path.join(self.skill_dir(i, name), skills.MARKER)))
        for name in self.names:
            self.assertTrue(os.path.isfile(os.path.join(self.paths.agy_skills, name, "SKILL.md")))
            self.assertTrue(os.path.isfile(os.path.join(self.paths.agy_skills, name, skills.MARKER)))

    def test_a_second_run_changes_nothing(self):
        self.run_step()
        self.assertFalse(self.run_step()["changed"])

    def test_dry_run_writes_nothing(self):
        self.assertTrue(self.run_step(dry=True)["changed"])
        self.assertFalse(os.path.exists(self.paths.claude_skills[0]))

    def test_a_skill_of_the_owners_with_the_same_name_is_skipped_with_a_warning(self):
        mine = self.skill_dir(0, "operating-stile")
        os.makedirs(mine)
        with open(os.path.join(mine, "SKILL.md"), "w", encoding="utf-8") as f:
            f.write("my own skill\n")
        res = self.run_step()
        with open(os.path.join(mine, "SKILL.md"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "my own skill\n")
        self.assertFalse(os.path.exists(os.path.join(mine, skills.MARKER)))
        self.assertIn("warning: skipped", res["detail"])
        self.assertIn("operating-stile", res["detail"])
        # the other skill, and the other account's folder, still install
        self.assertTrue(os.path.isfile(os.path.join(self.skill_dir(0, "cleaning-up-worktrees"), "SKILL.md")))
        self.assertTrue(os.path.isfile(os.path.join(self.skill_dir(1, "operating-stile"), "SKILL.md")))

    def test_a_plain_file_or_a_dangling_symlink_at_the_skill_path_is_foreign(self):
        for i, kind in enumerate(("file", "dangling")):
            mine = self.skill_dir(i, "operating-stile")
            os.makedirs(os.path.dirname(mine), exist_ok=True)
            if kind == "file":
                with open(mine, "w", encoding="utf-8") as f:
                    f.write("not a folder\n")
            else:
                try:
                    os.symlink(os.path.join(self.tmp, "nowhere"), mine)
                except (OSError, NotImplementedError):
                    self.skipTest("symlinks are not available")
        res = self.run_step()
        self.assertEqual(res["detail"].count("warning: skipped"), 2)
        with open(self.skill_dir(0, "operating-stile"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "not a folder\n")
        self.assertTrue(os.path.islink(self.skill_dir(1, "operating-stile")))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "nowhere")))

    def test_an_install_killed_mid_copy_leaves_no_folder_at_the_skill_path_and_the_next_install_completes(self):
        def boom(files):
            raise KeyboardInterrupt  # the marker is written after the files, inside the temp folder
        with mock.patch.object(install.skills, "marker_text", boom):
            with self.assertRaises(KeyboardInterrupt):
                self.run_step()
        self.assertFalse(os.path.exists(self.skill_dir(0, "operating-stile")))
        res = self.run_step()
        self.assertNotIn("warning", res["detail"])
        for name in self.names:
            self.assertTrue(os.path.isfile(os.path.join(self.skill_dir(0, name), skills.MARKER)))
        leftovers = [n for n in os.listdir(self.paths.claude_skills[0]) if n.startswith(".")]
        self.assertEqual(leftovers, [])

    def test_a_stale_temp_folder_from_a_killed_install_is_swept(self):
        stale = os.path.join(self.paths.claude_skills[0], ".operating-stile.stile-tmp-abc")
        os.makedirs(stale)
        self.run_step()
        self.assertFalse(os.path.exists(stale))

    def test_an_outdated_stile_skill_is_rewritten_and_a_stale_file_removed(self):
        self.run_step()
        d = self.skill_dir(0, "operating-stile")
        with open(os.path.join(d, "SKILL.md"), "w", encoding="utf-8") as f:
            f.write("old\n")
        with open(os.path.join(d, "gone.md"), "w", encoding="utf-8") as f:
            f.write("no longer shipped\n")
        res = self.run_step()
        self.assertTrue(res["changed"])
        self.assertFalse(os.path.exists(os.path.join(d, "gone.md")))
        with open(os.path.join(d, "SKILL.md"), "rb") as f:
            self.assertEqual(f.read(), skills.shipped()["operating-stile"]["SKILL.md"])
        self.assertFalse(self.run_step()["changed"])

    def test_the_install_set_includes_the_step_on_both_placements(self):
        self.assertIn(install.step_skills, install.STEPS[("wsl", "user")])
        self.assertIn(install.step_skills, install.STEPS[("windows", "user")])

    def test_doctor_reports_missing_outdated_and_current(self):
        env = {"HOME": os.path.join(self.tmp, "home")}

        def ctx():
            def read(path):
                try:
                    with open(path, "rb") as f:
                        return f.read()
                except OSError:
                    return None
            return DoctorCtx(run=None, read_file=read, now=lambda: 0.0, other_doctor=None, env=env, listdir=os.listdir,
                             find_clones=lambda *a: [], mtime=lambda p: None, exists=os.path.exists)

        self.assertEqual(check_dx12(M, "wsl", ctx()).status, "warn")
        self.run_step()
        self.assertEqual(check_dx12(M, "wsl", ctx()).status, "ok")
        with open(os.path.join(self.paths.agy_skills, "operating-stile", skills.MARKER), "w", encoding="utf-8") as f:
            f.write("owned by stile; digest 0\n")
        self.assertEqual(check_dx12(M, "wsl", ctx()).status, "warn")
        self.run_step()
        self.assertEqual(check_dx12(M, "wsl", ctx()).status, "ok")
        with open(os.path.join(self.skill_dir(0, "operating-stile"), skills.MARKER), "w", encoding="utf-8") as f:
            f.write("owned by stile; digest 0\n")
        self.assertEqual(check_dx12(M, "wsl", ctx()).status, "warn")


if __name__ == "__main__":
    unittest.main()
