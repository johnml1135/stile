import unittest
from types import SimpleNamespace
from unittest import mock

from stile import twin
from stile.errors import Refused
from tests.test_guard_rules import fired


class TwinRollback(unittest.TestCase):
    def test_fetch_failure_preserves_existing_dirty_peer(self):
        peer = {'dirty': True}
        calls = []
        def other(m, p, run, argv):
            calls.append(argv)
            if argv[0] == 'fetch-other':
                raise Refused('fetch failed')
            if argv[0] == 'twin':
                peer.clear()
        facts = SimpleNamespace(name='r')
        own = SimpleNamespace(created=True, hook_failed=False, path='/local')
        with mock.patch.object(twin.worktrees, '_facts', return_value=facts), \
             mock.patch.object(twin.worktrees, '_own_clone', return_value='/clone'), \
             mock.patch.object(twin, '_resolve', return_value='a' * 40), \
             mock.patch.object(twin.worktrees, '_rev', return_value=None), \
             mock.patch.object(twin, '_twin_path', return_value='/local'), \
             mock.patch.object(twin.gitx, 'run_git'), \
             mock.patch.object(twin.worktrees, 'new_worktree', return_value=own), \
             mock.patch.object(twin.worktrees, 'remove_worktree'), \
             mock.patch.object(twin, '_call_other', side_effect=other):
            with self.assertRaises(Refused):
                twin.new_twin(None, 'windows', 'r', 'main')
        self.assertEqual(peer, {'dirty': True})
        self.assertFalse(any(c[0] == 'twin' for c in calls))
