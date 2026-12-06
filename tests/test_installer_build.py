from hashlib import sha256
import json
from pathlib import Path
import tempfile
import unittest
from zipfile import ZipFile

from tools.build_windows_installer import PORTABLE_ROOT, read_package, write_asset_hashes


class InstallerBuildTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        self.zip = self.root / 'sample.zip'
        self.report = self.root / 'archive-verification.json'
        self.files = {
            'BUILD-INFO.json': json.dumps({'application_version': '0.2.0a3.dev10',
                                           'build_commit': 'e' * 40}).encode(),
            'DeepSeekQuotaGuardAI.exe': b'entry',
            'operator-ai/asset-lock.json': b'new operator lock',
            'local-ai/asset-lock.json': b'diagnostics lock',
            '_internal/browser-runtime/chrome.exe': b'browser',
            'templates/sample.xlsx': b'template',
        }
        with ZipFile(self.zip, 'w') as archive:
            for name, content in self.files.items():
                archive.writestr(PORTABLE_ROOT + name, content)
        self.digest = sha256(self.zip.read_bytes()).hexdigest()
        self.record = {'passed': True, 'stage': 'complete', 'zip_sha256': self.digest,
                       'zip_bytes': self.zip.stat().st_size}
        self.report.write_text(json.dumps(self.record), encoding='utf-8')

    def test_asset_identity_covers_only_the_bundled_models_and_browser(self):
        manifest = self.root / 'assets.tsv'
        write_asset_hashes(self.zip, manifest)
        self.assertEqual(set(manifest.read_text(encoding='utf-8').splitlines()),
                         {sha256(self.files[name]).hexdigest() + '\t' + name for name in
                          ('operator-ai/asset-lock.json', 'local-ai/asset-lock.json',
                           '_internal/browser-runtime/chrome.exe')})

    def test_version_directory_and_payload_are_bound_to_the_verified_zip(self):
        length, digest, version, release = read_package(self.zip, self.report)
        self.assertEqual((length, digest, version), (self.zip.stat().st_size, self.digest, '0.2.0a3.dev10'))
        self.assertIn('eeeeeeeee', release)
        self.assertIn(self.digest[:12], release)
        for change in ({'passed': False}, {'zip_bytes': length - 1}, {'stage': 'check_zip_and_extract'}):
            with self.subTest(change=change):
                self.report.write_text(json.dumps(self.record | change), encoding='utf-8')
                with self.assertRaises(ValueError):
                    read_package(self.zip, self.report)
