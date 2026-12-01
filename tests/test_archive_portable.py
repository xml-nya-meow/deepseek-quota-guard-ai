import hashlib
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from tools.archive_portable import archive_portable


class PortableArchiveTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.bundle = self.root/'candidate'
        self.runtime = self.bundle/'_internal/browser-runtime'
        self.runtime.mkdir(parents=True)
        (self.runtime/'chrome.exe').write_bytes(b'fake browser')
        (self.runtime/'empty').mkdir()
        self.reference = self.root/'reference'
        shutil.copytree(self.runtime, self.reference)
        (self.bundle/'DeepSeekQuotaGuardAI.exe').write_bytes(b'fake application')
        (self.bundle/'BUILD-INFO.json').write_text('{}', encoding='utf-8')
        (self.bundle/'说明.txt').write_bytes(b'tiny fixture' * 40)
        self.archive = self.root/'candidate.zip'
        self.qa = self.root/'qa'

    def run_tool(self):
        return archive_portable(self.bundle, self.reference, self.archive, self.qa)

    def test_zip64_crc_hashes_and_clean_extraction(self):
        # Exercise the large-archive format at a tiny threshold.
        with patch('zipfile.ZIP64_LIMIT', 256):
            result = self.run_tool()
        self.assertTrue(result['passed'])
        self.assertEqual(result['browser_files_compared'], 1)
        self.assertEqual(result['file_count'], 4)
        self.assertEqual(result['zip_sha256'], hashlib.sha256(self.archive.read_bytes()).hexdigest())
        self.assertIn(b'PK\x06\x06', self.archive.read_bytes())
        with ZipFile(self.archive) as archive:
            self.assertIsNone(archive.testzip())
        self.assertEqual(json.loads((self.qa/'archive-verification.json').read_text(encoding='utf-8')), result)
        for original in self.bundle.rglob('*'):
            extracted = self.qa/self.bundle.name/original.relative_to(self.bundle)
            if original.is_dir():
                self.assertTrue(extracted.is_dir())
            else:
                self.assertEqual(extracted.read_bytes(), original.read_bytes())

    def test_same_length_browser_change_is_rejected_before_publication(self):
        (self.reference/'chrome.exe').write_bytes(b'FAKE BROWSER')
        with self.assertRaisesRegex(ValueError, 'Reference browser SHA-256 mismatch'):
            self.run_tool()
        self.assertFalse(self.archive.exists())
        self.assertFalse(json.loads((self.qa/'archive-verification.json').read_text())['passed'])

    def test_reference_browser_missing_or_extra_paths_are_rejected(self):
        (self.reference/'unexpected.txt').touch()
        with self.assertRaisesRegex(ValueError, 'Browser paths mismatch'):
            self.run_tool()
        self.assertFalse(self.archive.exists())

    def test_crc_failure_never_publishes_a_zip(self):
        with patch.object(ZipFile, 'testzip', return_value='candidate/说明.txt'):
            with self.assertRaisesRegex(ValueError, 'ZIP CRC failed'):
                self.run_tool()
        self.assertFalse(self.archive.exists())
        self.assertFalse((self.qa/self.bundle.name).exists())

    def test_extracted_file_is_independently_compared(self):
        extractall = ZipFile.extractall

        def corrupt(archive, destination):
            extractall(archive, destination)
            (destination/'candidate'/'说明.txt').write_bytes(b'corrupt')

        with patch.object(ZipFile, 'extractall', corrupt):
            with self.assertRaisesRegex(ValueError, 'Extracted file SHA-256 mismatch'):
                self.run_tool()
        self.assertFalse(self.archive.exists())

    def test_does_not_reuse_output_or_write_below_candidate(self):
        self.archive.write_bytes(b'existing archive')
        with self.assertRaises(FileExistsError):
            self.run_tool()
        self.assertEqual(self.archive.read_bytes(), b'existing archive')
        self.assertFalse(self.qa.exists())
        with self.assertRaises(ValueError):
            archive_portable(self.bundle, self.reference, self.bundle/'bad.zip', self.qa)
        self.qa.mkdir()
        with self.assertRaises(FileExistsError):
            archive_portable(self.bundle, self.reference, self.root/'fresh.zip', self.qa)
        self.assertEqual(list(self.qa.iterdir()), [])
