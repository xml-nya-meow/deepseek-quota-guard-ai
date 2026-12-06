"""Installed mode points at stable user data. Its isolated verifier cannot start a live client."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import main
from quota_guard.installer_fixture import MARKER, check_upgrade_fixture, seed_upgrade_fixture
from quota_guard.workspace import POINTER


class InstallerFixtureTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='offline-acceptance-upgrade-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / 'Data'
        self.home.mkdir()
        self.marker = self.root / 'OFFLINE-FIXTURE.txt'
        self.marker.write_text(MARKER, encoding='utf-8')

    def test_actual_gui_reopens_original_pending_ledger_without_browser_or_default_registry(self):
        expected = seed_upgrade_fixture(self.home)
        with patch('sys.argv', ['app', '--offline-upgrade-check', '--data-dir', str(self.home)]):
            self.assertEqual(main.main(), 0)
        evidence = json.loads((self.root / 'upgrade-reopen.json').read_text(encoding='utf-8'))
        self.assertEqual({k: evidence[k] for k in expected}, expected)
        self.assertEqual((evidence['status'], evidence['browser_starts'], evidence['real_requests']),
                         ('unknown_result', 0, 0))
        self.assertTrue(evidence['window_destroyed'])
        self.assertCountEqual(evidence['workspace_pages'],
                              ['overview', 'people', 'fees', 'manage', 'recovery', 'gateway', 'activity', 'settings'])
        self.assertTrue(evidence['detached_and_docked'])
        self.assertEqual(evidence['simultaneous_detached_pages'], 2)
        with self.assertRaises(ValueError):
            seed_upgrade_fixture(self.home)

    def test_foreign_pointer_is_rejected_before_loading_its_ledger(self):
        seed_upgrade_fixture(self.home)
        (self.home / POINTER).write_text(json.dumps({'schema':1, 'folder':str(self.root / 'foreign')}),
                                        encoding='utf-8')
        with (patch('quota_guard.installer_fixture.current_ledger') as resolve,
              patch('quota_guard.ui.App') as gui, self.assertRaises(ValueError)):
            check_upgrade_fixture(self.home)
        resolve.assert_not_called()
        gui.assert_not_called()
        self.assertFalse((self.root / 'foreign').exists())

    def test_unmarked_directory_and_hardlinked_data_are_rejected(self):
        self.marker.unlink()
        with self.assertRaises(FileNotFoundError):
            seed_upgrade_fixture(self.home)
        self.marker.write_text(MARKER, encoding='utf-8')
        witness = self.root / 'unchanged'
        witness.write_text('keep', encoding='utf-8')
        os.link(witness, self.home/'not-a-fixture')
        with self.assertRaises(ValueError):
            seed_upgrade_fixture(self.home)
        self.assertEqual(witness.read_text(encoding='utf-8'), 'keep')

    def test_normal_data_home_receives_production_registry_and_never_runs_verifier(self):
        with (patch('sys.argv', ['app','--data-dir', str(self.home)]), patch('main.tk.Tk'),
              patch('quota_guard.ui.App') as gui, patch('quota_guard.installer_fixture.check_upgrade_fixture') as verify):
            main.main()
        self.assertEqual(gui.call_args.kwargs['home_folder'], self.home.resolve())
        self.assertIsNone(gui.call_args.kwargs['responsibility_directory'])
        verify.assert_not_called()
