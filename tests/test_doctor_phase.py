import argparse
import unittest
from types import SimpleNamespace
from unittest import mock

from stile import doctor
from tests.test_guard_rules import M
from tests.test_doctor_repo import Fake, Proc


class DoctorPhase(unittest.TestCase):
    def test_repo_scope_does_not_check_unswitched_repositories(self):
        repo = M.repos[0].name
        args = argparse.Namespace(only='D-R2', local=True, placement='wsl', repo=repo)
        target = M.repo(repo)
        fake = Fake(answers={'config --get remote.origin.url': Proc(0, target.origin + '\n', '')},
                    dirs={target.clone(M, 'wsl'): []})
        with mock.patch.object(doctor, 'default_ctx', return_value=fake.ctx(other_doctor=None)):
            result = doctor.cmd_doctor(M, 'wsl', args)
        self.assertEqual(len(result['checks']), 1)
        self.assertEqual(result['checks'][0]['status'], 'ok')
        self.assertEqual(result['checks'][0]['detail']['repo'], repo)

    def test_repo_scope_is_forwarded_to_peer(self):
        with mock.patch.object(doctor.placement, 'other_placement_argv', side_effect=lambda m, p, a: a), \
             mock.patch.object(doctor.cli, 'run_other', return_value={'checks': []}) as relay:
            ctx = doctor.default_ctx(M, 'windows', only='D-R2', repo=M.repos[0].name)
            ctx.other_doctor()
        self.assertIn('--repo', relay.call_args.args[0])
        self.assertIn(M.repos[0].name, relay.call_args.args[0])
