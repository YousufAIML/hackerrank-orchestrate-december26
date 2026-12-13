import sys
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from package_submission import sanitize, write_zip


class PackagingTests(unittest.TestCase):
    def test_archive_blocks_environment_files_and_credentials(self):
        with tempfile.TemporaryDirectory() as folder:
            archive = Path(folder) / 'code.zip'
            with self.assertRaisesRegex(ValueError, 'credential file'):
                write_zip(archive, [('nested/.env', b'local')], [])
            with self.assertRaisesRegex(ValueError, 'credential material'):
                write_zip(archive, [('trace.json', b'test-private-value')], ['test-private-value'])
            write_zip(archive, [('README.md', b'clean')], ['test-private-value'])
            with ZipFile(archive) as saved:
                self.assertEqual(saved.namelist(), ['README.md'])
                self.assertIsNone(saved.testzip())

    def test_trace_redactions_preserve_structured_text(self):
        import json
        original = json.dumps({'content': 'token=test-private-value key=sk-abcdefghijklmnopqrstuv'})
        clean = sanitize(original, ['test-private-value'])
        self.assertNotIn('test-private-value', clean)
        self.assertNotIn('sk-abcdefghijklmnopqrstuv', clean)
        self.assertIn('content', json.loads(clean))


if __name__ == '__main__':
    unittest.main()
