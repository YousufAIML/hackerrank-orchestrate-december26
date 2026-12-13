"""Production batch assembly and restart coverage without provider access."""
import csv
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from data import DATASET
from model import ModelConfig
from run_submission import run_full
from output_validator import validate_output


class SubmissionRunnerTests(unittest.TestCase):
    def test_parallel_api_rows_retain_order_hashes_and_resume_without_calls(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with (DATASET / 'sample_marketing_requests.csv').open(newline='', encoding='utf-8') as source:
                reader = csv.DictReader(source)
                fields = reader.fieldnames
                rows = [next(reader), next(reader)]
            requests = root / 'requests.csv'
            with requests.open('w', newline='', encoding='utf-8') as stream:
                writer = csv.DictWriter(stream, fields, lineterminator='\n')
                writer.writeheader()
                writer.writerows(rows)
            config = ModelConfig('openai', {role: 'gpt-6.1-terra' for role in
                ('interpret', 'definition', 'rationale', 'creative_image', 'creative_video')},
                {role: 'medium' for role in
                ('interpret', 'definition', 'rationale', 'creative_image', 'creative_video')}, '')
            output = root / 'output.csv'
            with patch('model.ModelConfig.load', return_value=config):
                usage = run_full(requests, output, root / 'run', workers=2, cache_only=True)
                first = output.read_bytes()
                with patch('run_submission.run', side_effect=AssertionError('resume called agent')):
                    run_full(requests, output, root / 'run', workers=2, cache_only=True)
            self.assertEqual(first, output.read_bytes())
            self.assertEqual(usage['totals']['attempts'], 0)
            self.assertFalse(validate_output(output, requests, strict=True).issues)
            for ordinal, row in enumerate(rows, 1):
                trace = json.loads((root / 'run/traces' / (row['case_id'] + '.json')).read_bytes())
                self.assertEqual(trace['row_number'], ordinal)
                self.assertEqual(trace['csv_row_sha256'], hashlib.sha256(trace['row'].encode()).hexdigest())


if __name__ == '__main__':
    unittest.main()
