import sys
import unittest
import tempfile
import csv
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch, MagicMock
from decimal import Decimal
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from data import DatasetReader, read_requests
from test_feasibility import proposed_test
from evaluation.main import evaluate_run, Verdict
from reporting import HEADER


class FullRunRegressions(unittest.TestCase):
    def test_what_ab_test_would_requires_two_arms_and_one_setup_fee(self):
        request = next(r for r in read_requests() if
                       'What A/B test would show whether leading with compatibility helps?' in r.question)
        with DatasetReader() as reader:
            evidence = reader.load_case(request)
        ad = next(ad for ad in evidence.ads if ad.ad_source == 'campaign')
        proposal = proposed_test(request, Decimal(55), ad, evidence)
        self.assertEqual(proposal['estimated_cost_usd'], 56)
        self.assertEqual(proposal['available_for_test_usd'], 55)
        self.assertFalse(proposal['fits_budget'])
        self.assertEqual(len(proposal['arms']), 2)

    def test_contract_issue_case_ids_are_not_substring_matches(self):
        request = read_requests()[0]
        requests = [replace(request, case_id=value) for value in ('case_12', 'case_123')]
        contract = SimpleNamespace(issues=['case_123 comparisons_json: missing proposal'])
        reader = MagicMock()
        reader.__enter__.return_value.load_case.return_value = object()
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            output = root / 'output.csv'
            with output.open('w', encoding='utf-8', newline='') as stream:
                writer = csv.DictWriter(stream, HEADER, lineterminator='\n')
                writer.writeheader()
                for r in requests:
                    writer.writerow({key: r.case_id if key == 'case_id' else
                                     str(r.budget_usd) if key == 'unallocated_budget_usd' else
                                     'decision' if key == 'rationale' else '[]' for key in HEADER})
            with patch('evaluation.main.validate_output', return_value=contract), \
                    patch('evaluation.main.read_requests', return_value=requests), \
                    patch('evaluation.main.DatasetReader', return_value=reader), \
                    patch('evaluation.main.evaluate_case', side_effect=lambda request, *args:
                          Verdict(request.case_id, 'pass', ())):
                verdicts, _ = evaluate_run(output, root / 'requests.csv', root, root / 'report.md')
        self.assertEqual([(v.case_id, v.status) for v in verdicts],
                         [('case_12', 'pass'), ('case_123', 'fail')])

    def test_max_confirmed_outcomes_uses_count_unit_and_pass_verdict_lists_steps(self):
        from agent import AgentCase
        from booking import BookingContract
        from evidence import DefinitionJudgment, SnapshotIntent, select_snapshots
        from interpretation import RuntimeIntent
        from main import plan_case
        from metrics import MetricIntent
        from planning import MaterialGateJudgment, PlanningIntent
        from reporting import csv_record, row_from_case, write_trace
        from source_rules import Target, TextAuthority
        from dataclasses import asdict
        request = next(r for r in read_requests() if r.objective == 'max_confirmed_outcomes')
        with DatasetReader() as reader:
            evidence = reader.load_case(request)
            judgments = tuple(DefinitionJudgment(evidence.brief.sha256, d, 'matching',
                'qualifying outcome', 1, 'compatible outcome', d is None)
                for d in {o.measurement_definition for o in evidence.outcomes
                          if o.event == request.success_event and o.stage == 'outcome'})
            planning = PlanningIntent(material_gate=MaterialGateJudgment('clear', 'sourced', (request.case_id,)),
                booking=BookingContract('divisible', TextAuthority(request.case_id, request.question),
                                        target=Target('case')))
            plan = plan_case(request, reader, definition_judgments=judgments, planning_intent=planning)
        intent = RuntimeIntent(SnapshotIntent(), MetricIntent(), planning, (), (), ())
        case = AgentCase(plan, judgments, (), (), 'Source-based decision.', (), (), intent=intent)
        row = row_from_case(evidence, case)
        metrics = json.loads(row['decision_metrics_json'])
        self.assertTrue(metrics and all(m['primary']['unit'] == 'count' for m in metrics))
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            output = root / 'output.csv'
            record = csv_record(row)
            output.write_bytes((','.join(HEADER) + '\n').encode() + record)
            selected = select_snapshots(evidence, SnapshotIntent(), judgments)
            write_trace(root / f'{request.case_id}.json', evidence, case, 1, record,
                        {'report_selection': asdict(selected)})
            report = root / 'evaluation.md'
            req_csv = root / 'marketing_requests.csv'
            with req_csv.open('w', encoding='utf-8', newline='') as stream:
                fields = [k for k in asdict(request) if k != 'source']
                writer = csv.DictWriter(stream, fields, lineterminator='\n')
                writer.writeheader()
                writer.writerow({k: '' if v is None else str(v) for k, v in asdict(request).items() if k != 'source'})
            verdicts, contract = evaluate_run(output, req_csv, root, report)
            self.assertFalse(contract.issues)
            self.assertEqual(verdicts[0].status, 'pass')
            self.assertTrue(verdicts[0].steps)
            report_text = report.read_text(encoding='utf-8')
            self.assertIn(f'## {request.case_id}: pass', report_text)
            self.assertIn('- step: trace & CSV row SHA-256 verified', report_text)


if __name__ == '__main__':
    unittest.main()
