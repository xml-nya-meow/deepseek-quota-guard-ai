"""Windows resolves the production responsibility directory through the user's known folder."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from quota_guard.responsibility_registry import RegistryError, ResponsibilityRegistry, default_registry_directory


def _child(home):
    # A redirected account can have an absolute Known Folder independent of
    # USERPROFILE. Verify isolation before opening the app or reading its store.
    expected = Path(os.environ['USERPROFILE']) / 'AppData' / 'Local' / 'DeepSeekQuotaGuardAI' / 'responsibility'
    if default_registry_directory() != expected:
        return 77
    from quota_guard.ui import App
    import main

    evidence = {}
    def actual_app(window, folder, **options):
        assert options['responsibility_directory'] is None
        window.withdraw()
        app = App(window, folder, **options)
        until = time.monotonic() + 10
        def check_loaded():
            if app.initial_load_pending and time.monotonic() < until:
                window.after(25, check_loaded)
                return
            evidence.update(window_ready=not app.initial_load_pending and bool(app.tree.winfo_exists()),
                            scope=app.responsibility_gate.registry.directory == expected,
                            correct_home=app.home_folder == home and app.store is not None and app.store.folder == home,
                            no_management=not app.automatic and not app.observing and app.browser is None,
                            fresh=app.config is None and not app.open_ledger_failed)
            app.close()
        window.after(100, check_loaded)
        return app

    with (patch('sys.argv', ['DeepSeekQuotaGuardAI.exe', '--data-dir', str(home)]),
          patch('quota_guard.ui.App', side_effect=actual_app),
          patch('tkinter.messagebox.showerror', side_effect=AssertionError('Unexpected startup error'))):
        main.main()
    try:
        ResponsibilityRegistry().snapshot()
    except RegistryError as exc:
        evidence['missing_registry_blocks'] = exc.reason_code == 'REGISTRY_MISSING'
    evidence['registry_untouched'] = not expected.exists() and not expected.with_suffix('.anchor.json').exists()
    print(json.dumps(evidence))
    return 0


@unittest.skipUnless(os.name == 'nt', 'Requires the Windows Known Folder API and Tk')
class InstalledStartupTests(unittest.TestCase):
    def test_new_windows_profile_opens_normal_gui_without_creating_management_scope(self):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            profile = root / 'Profile'
            home = root / 'Data'
            local = profile / 'AppData' / 'Local'
            roaming = profile / 'AppData' / 'Roaming'
            local.mkdir(parents=True)
            roaming.mkdir()
            source = Path(__file__).resolve().parents[1]
            env = dict(os.environ, USERPROFILE=str(profile), LOCALAPPDATA=str(local), APPDATA=str(roaming),
                       PYTHONPATH=str(source), PYTHONUTF8='1')
            child = subprocess.run([sys.executable, '-B', str(Path(__file__).resolve()), str(home)],
                                   env=env, capture_output=True, text=True, encoding='utf-8', timeout=30)
            if child.returncode == 77:
                self.skipTest('The configured Windows Known Folder does not follow the isolated test profile.')
            self.assertEqual(child.returncode, 0, child.stderr)
            self.assertEqual(json.loads(child.stdout), dict(window_ready=True, scope=True, correct_home=True,
                             no_management=True, fresh=True, missing_registry_blocks=True, registry_untouched=True))


if __name__ == '__main__':
    raise SystemExit(_child(Path(sys.argv[1]).resolve()))
