import tempfile
import tkinter as tk
import unittest
from tk_cleanup import release_tk_fixture
from pathlib import Path
from unittest.mock import patch

from quota_guard.ui import App


class WorkspaceOperationsTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(release_tk_fixture, self, 'root', 'app', 'views')
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        home = Path(scratch.name)
        self.root = tk.Tk()
        self.root.withdraw()
        self.app = App(self.root, home / 'ledger', home_folder=home,
                       responsibility_directory=home / 'registry')
        self.addCleanup(self.close)
        self.app.load_folder()
        self.views = self.app.desktop.operation_views

    def close(self):
        self.app._pause_lifecycle_timers()
        self.app.folder_lock.close()
        self.root.destroy()

    def test_manage_view_uses_primary_commands_and_saves_interval_independently(self):
        self.app.desktop.go('manage')
        self.app._update_buttons()
        self.assertTrue(self.views.start.instate(['disabled']))
        self.assertTrue(self.views.stop.instate(['disabled']))
        self.app.poll_interval_var.set('17')
        self.app.buttons['poll_interval'].invoke()
        self.assertEqual(self.app.poll_interval_seconds, 17)
        self.assertFalse(self.app.observing)
        self.assertIsNone(self.app.browser)
        self.app.desktop.go('settings')
        self.app.desktop.go('manage')
        self.assertEqual(self.app.poll_interval_var.get(), '17')

    def test_recovery_selection_identifies_its_original_operation_and_clears_between_ledgers(self):
        self.app.desktop.go('recovery')
        event = dict(id=42, kind='action', name='Synthetic target', tracking_id='fixture-target',
                     operation_id='fixture-original-operation', status='unknown_result')
        self.app.activity_report.show([], [event], ledger='fixture-first')
        self.views.refresh()
        self.views.pending.selection_set('42')
        self.views._selection()
        with patch.object(self.app, '_locate_report_operation') as locate:
            self.views.locate.invoke()
            locate.assert_called_once_with(event['operation_id'], event['tracking_id'])
        self.app.activity_report.show([], [], ledger='fixture-second')
        self.views.refresh()
        self.assertFalse(self.views.pending.get_children())
        self.assertTrue(self.views.locate.instate(['disabled']))
        self.assertFalse(self.app.observing)
