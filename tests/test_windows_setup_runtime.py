"""Small ZIP fixtures exercise the same Windows installer as the large portable package."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest
from zipfile import ZIP_DEFLATED, ZipFile

from tools.build_windows_installer import build_installer


@unittest.skipUnless(os.name == 'nt', 'Windows installer')
class WindowsSetupTests(unittest.TestCase):
    deep_asset = '_internal/browser-runtime/' + 'nested-chromium-resource/' * 11 + 'gdocs_script.js'

    @classmethod
    def setUpClass(cls):
        cls.scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.scratch.cleanup)
        root = Path(cls.scratch.name)
        cls.versions = []
        for revision in (1, 2):
            version = f'0.0.dev{revision}'
            archive = root / f'{version}.zip'
            with ZipFile(archive, 'w', ZIP_DEFLATED) as zipped:
                prefix = 'DeepSeekQuotaGuardAI/'
                for folder in ('', '_internal/', '_internal/browser-runtime/', 'operator-ai/', 'local-ai/'):
                    zipped.writestr(prefix + folder, '')
                zipped.writestr(prefix + 'BUILD-INFO.json', json.dumps({
                    'application_version': version, 'build_commit': str(revision) * 40}))
                zipped.writestr(prefix + 'DeepSeekQuotaGuardAI.exe', 'synthetic release ' + version)
                if revision == 2:
                    icon = Path(__file__).resolve().parents[1] / 'quota_guard/assets/whale-icon.ico'
                    zipped.write(icon, prefix + '_internal/quota_guard/assets/' + icon.name)
                for folder in ('operator-ai/', 'local-ai/'):
                    zipped.writestr(prefix + folder + 'asset-lock.json', '{}')
                zipped.writestr(prefix + 'operator-ai/model.gguf', b'fixture model')
                zipped.writestr(prefix + '_internal/browser-runtime/chrome', b'fixture browser')
                zipped.writestr(prefix + cls.deep_asset, b'libraille fixture')
            report = root / f'{version}.json'
            report.write_text(json.dumps({
                'passed': True, 'stage': 'complete', 'zip_bytes': archive.stat().st_size,
                'zip_sha256': hashlib.sha256(archive.read_bytes()).hexdigest()}), encoding='utf-8')
            setup = root / f'{version}.exe'
            result = build_installer(archive, report, setup)
            cls.versions.append((setup, result['release_id']))

    def setUp(self):
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.assertEqual(self.root.parent, Path(tempfile.gettempdir()).resolve())
        self.addCleanup(shutil.rmtree, '\\\\?\\' + str(self.root))
        self.program = self.root / 'Programs' / 'DeepSeekQuotaGuardAI'

    def install(self, setup, *, ok=True):
        result = subprocess.run([str(setup), '--test-root', str(self.root), '--quiet', '--no-launch'],
                                capture_output=True, timeout=60)
        self.assertEqual(result.returncode == 0, ok, result.stderr)

    def test_upgrade_links_equal_assets_and_preserves_foreign_shortcut_and_old_release(self):
        old, new = self.versions
        self.root.joinpath('Desktop').mkdir()
        foreign = self.root / 'Desktop/DeepSeek 额度管理.lnk'
        foreign.write_bytes(b'unrelated file')
        self.install(old[0])
        self.root.joinpath('Data').mkdir(exist_ok=True)
        pending = self.root / 'Data/pending-operation.json'
        pending.write_text('original', encoding='utf-8')
        source = self.program / 'versions' / old[1]
        # Simulate an interrupted unpack, before the version switch.
        stage = self.program / 'versions/.extracting'
        stage.mkdir()
        (stage / '.quota-extraction').write_bytes((source / '.quota-extraction').read_bytes())
        (stage / 'half-written-model').write_bytes(b'incomplete')
        self.install(new[0])
        target = self.program / 'versions' / new[1]
        self.assertFalse(stage.exists())
        self.assertEqual((self.program / 'current.txt').read_text(encoding='utf-8'), new[1])
        self.assertEqual(pending.read_text(encoding='utf-8'), 'original')
        self.assertEqual(foreign.read_bytes(), b'unrelated file')
        self.assertEqual(len(list((self.root / 'Desktop').glob('*.lnk'))), 2)
        self.assertTrue((source / 'operator-ai/model.gguf').samefile(target / 'operator-ai/model.gguf'))
        self.assertTrue((source / '_internal/browser-runtime/chrome').samefile(target / '_internal/browser-runtime/chrome'))
        self.assertFalse((source / 'DeepSeekQuotaGuardAI.exe').samefile(target / 'DeepSeekQuotaGuardAI.exe'))
        self.assertLess((self.program / 'Launch.exe').stat().st_size, new[0].stat().st_size)
        asset = target / 'operator-ai/model.gguf'
        identity = asset.stat().st_ino, asset.stat().st_mtime_ns
        self.install(new[0])
        self.assertEqual((asset.stat().st_ino, asset.stat().st_mtime_ns), identity)

    def test_upgrading_an_unbranded_install_updates_the_shortcut_launcher_and_setup_icons(self):
        from tools.verify_windows_install import verify_executable_icon

        old, new = self.versions
        self.install(old[0])
        link, = (self.root / 'Desktop').glob('*.lnk')
        env = {**os.environ, 'DQG_QA_LINK':str(link)}
        command = "$link=(New-Object -ComObject WScript.Shell).CreateShortcut($env:DQG_QA_LINK); "
        # The original installer left IconLocation unspecified.
        subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command',
                        command + "$link.IconLocation=',0'; $link.Save()"], env=env, timeout=30, check=True)
        self.install(new[0])
        icon = self.program / 'versions' / new[1] / '_internal/quota_guard/assets/whale-icon.ico'
        launcher = self.program / 'Launch.exe'
        for executable in (new[0], launcher):
            sizes = verify_executable_icon(executable, icon)
            self.assertTrue({16, 32, 256}.issubset(sizes))
        command += "[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false); $link.IconLocation"
        location = subprocess.check_output(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', command],
                                           encoding='utf-8-sig', env=env, timeout=30)
        target, index = location.strip().rsplit(',', 1)
        self.assertEqual((Path(target), int(index)), (launcher, 0))

    def test_corrupt_update_keeps_original_activation_and_unknown_directory(self):
        old, new = self.versions
        self.install(old[0])
        data = self.root / 'Data'
        data.mkdir(exist_ok=True)
        pending = data / 'pending-operation.json'
        pending.write_bytes(b'fixture: possible-send/original-ID')
        damaged = self.root / 'broken.exe'
        content = bytearray(new[0].read_bytes())
        content[-100] ^= 1
        damaged.write_bytes(content)
        self.install(damaged, ok=False)
        self.assertEqual((self.program / 'current.txt').read_text(encoding='utf-8'), old[1])
        stage = self.program / 'versions/.extracting'
        stage.mkdir()
        marker = stage / 'user-file.txt'
        marker.write_bytes(b'outside installation transaction')
        self.install(new[0], ok=False)
        self.assertTrue(marker.is_file())
        self.assertEqual((self.program / 'current.txt').read_text(encoding='utf-8'), old[1])
        self.assertEqual(pending.read_bytes(), b'fixture: possible-send/original-ID')

    def test_foreign_program_root_is_left_intact_before_creating_a_shortcut_or_data(self):
        self.program.mkdir(parents=True)
        user_file = self.program / 'user.txt'
        user_file.write_bytes(b'existing folder')
        self.install(self.versions[0][0], ok=False)
        self.assertEqual(list(self.program.iterdir()), [user_file])
        self.assertEqual(user_file.read_bytes(), b'existing folder')
        self.assertFalse((self.root / 'Data').exists())
        self.assertFalse((self.root / 'Desktop').exists())

    def test_same_size_modified_asset_is_replaced_from_zip_without_modifying_old_release(self):
        old, new = self.versions
        self.install(old[0])
        source = self.program / 'versions' / old[1] / 'operator-ai/model.gguf'
        source.write_bytes(b'X' * len(b'fixture model'))
        self.install(new[0])
        target = self.program / 'versions' / new[1] / 'operator-ai/model.gguf'
        self.assertEqual(target.read_bytes(), b'fixture model')
        self.assertEqual(source.read_bytes(), b'X' * len(b'fixture model'))
        self.assertFalse(source.samefile(target))

    def test_deep_chromium_asset_extracts_links_and_survives_interrupted_stage_cleanup(self):
        old, new = self.versions
        self.install(old[0])
        # Use the extended name in the independent check even when the Windows
        # machine-wide policy does not opt unprefixed Python paths into MAX_PATH relief.
        versions = Path('\\\\?\\' + str(self.program / 'versions'))
        source = versions / old[1] / self.deep_asset
        self.assertGreater(len(str(source)), 300)
        self.assertEqual(source.read_bytes(), b'libraille fixture')
        stage = versions / '.extracting'
        stage.mkdir()
        (stage / '.quota-extraction').write_bytes((versions / old[1] / '.quota-extraction').read_bytes())
        abandoned = stage / self.deep_asset
        abandoned.parent.mkdir(parents=True)
        abandoned.write_bytes(b'incomplete')
        self.install(new[0])
        target = versions / new[1] / self.deep_asset
        self.assertEqual(target.read_bytes(), source.read_bytes())
        self.assertTrue(target.samefile(source))
        self.assertFalse(stage.exists())
        self.install(new[0])
        self.assertTrue(target.samefile(source))

    def compile_app_probe(self):
        # This executable only records its own path in the scratch data home. Use it
        # to observe the child actually launched by Windows, without opening an account.
        compiler = Path(os.environ['SystemRoot']) / 'Microsoft.NET/Framework64/v4.0.30319/csc.exe'
        source = self.root / 'probe.cs'
        source.write_text(
            'using System.IO; using System.Reflection; using System.Diagnostics; '
            'class Probe { static int Main(string[] args) { '
            'if (args.Length != 2 || args[0] != "--data-dir") return 1; '
            'string temp = Path.Combine(args[1], "probe.tmp"); '
            'File.WriteAllLines(temp, new string[]{Process.GetCurrentProcess().Id.ToString(), '
            'Assembly.GetExecutingAssembly().Location}); File.Move(temp, Path.Combine(args[1], "probe.txt")); '
            'return 0; } }', encoding='ascii')
        probe = self.root / 'probe.exe'
        subprocess.run([str(compiler), '/nologo', '/target:winexe', '/out:' + str(probe), str(source)],
                       check=True, timeout=30)
        return probe

    def assert_launched(self, command, app, home, env=None):
        import _winapi

        subprocess.run(command, env=env, check=True, timeout=15)
        receipt = home / 'probe.txt'
        for _ in range(100):
            if receipt.exists():
                break
            time.sleep(0.05)
        pid, launched = receipt.read_text(encoding='utf-8-sig').splitlines()
        self.assertEqual(Path(launched), app)
        try:
            handle = _winapi.OpenProcess(0x00100000, False, int(pid))  # SYNCHRONIZE
        except OSError as exc:
            if exc.winerror != 87:  # Process already exited.
                raise
        else:
            try:
                self.assertEqual(_winapi.WaitForSingleObject(handle, 5000), _winapi.WAIT_OBJECT_0)
            finally:
                _winapi.CloseHandle(handle)
        receipt.unlink()

    def test_double_click_installed_launcher_opens_current_version_with_same_data_home(self):
        probe = self.compile_app_probe()
        for setup, release in self.versions:
            self.install(setup)
            app = self.program / 'versions' / release / 'DeepSeekQuotaGuardAI.exe'
            shutil.copyfile(probe, app)
            self.assert_launched([self.program / 'Launch.exe'], app, self.root / 'Data')

    def test_installed_launcher_runs_when_profile_has_local_app_data_but_no_desktop(self):
        from tools.verify_windows_install import test_environment

        env = test_environment(self.root)
        local = Path(env['LOCALAPPDATA'])
        desktop = Path(env['USERPROFILE']) / 'Desktop'
        desktop.rmdir()
        # A domain might redirect known folders to an unrelated user's real
        # location. Confirm isolation before invoking the normal launcher.
        query = (
            '[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false); '
            '@([Environment]::GetFolderPath("LocalApplicationData"), '
            '[Environment]::GetFolderPath("DesktopDirectory")) | ConvertTo-Json -Compress')
        found = subprocess.check_output(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', query],
                                        env=env, timeout=30, encoding='utf-8')
        system_local, system_desktop = json.loads(found)
        if Path(system_local) != local or system_desktop:
            self.skipTest('This Windows profile redirects known folders outside the isolated test profile')
        setup, release = self.versions[0]
        # In this installation layout the launcher selects the normal user-data
        # directory. Limit every installer write, including its test shortcut.
        subprocess.run([setup, '--test-root', local, '--quiet', '--no-launch'], env=env,
                       check=True, timeout=60)
        program = local / 'Programs/DeepSeekQuotaGuardAI'
        app = program / 'versions' / release / 'DeepSeekQuotaGuardAI.exe'
        shutil.copyfile(self.compile_app_probe(), app)
        for options in ([], ['--launch-installed']):
            self.assert_launched([program / 'Launch.exe', *options], app, local / 'DeepSeekQuotaGuardAI/用户数据', env)
        self.assertFalse(desktop.exists())
