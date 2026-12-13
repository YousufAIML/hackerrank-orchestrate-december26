"""Exercise the Phase 0 tools with real sample rows and edited copies."""

import csv
import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from output_validator import JSON_COLUMNS, OUTPUT_HEADER, validate_output
from sample_scorer import DEFAULT_REFERENCE, format_report, score_output


SAMPLE_REQUESTS = DEFAULT_REFERENCE.with_name("sample_marketing_requests.csv")


class SampleFixture(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.output = Path(self.directory.name) / "output.csv"
        with DEFAULT_REFERENCE.open(encoding="utf-8", newline="") as stream:
            self.rows = list(csv.DictReader(stream))
        with SAMPLE_REQUESTS.open(encoding="utf-8", newline="") as stream:
            self.requests = {row["case_id"]: row for row in csv.DictReader(stream)}

    def write_output(self, header=OUTPUT_HEADER):
        with self.output.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=header, lineterminator="\n")
            writer.writeheader()
            writer.writerows(self.rows)
        return self.output

    def row_with_item(self, column, predicate=lambda item: True):
        for row in self.rows:
            items = json.loads(row[column])
            for index, item in enumerate(items):
                if predicate(item):
                    return row, items, index
        self.fail(f"sample has no matching entry in {column}")

    def validate_edit(self):
        return validate_output(self.write_output(), SAMPLE_REQUESTS)

    def score_edit(self):
        return score_output(self.write_output())


class OutputValidatorTests(SampleFixture):
    def test_worked_sample_passes(self):
        result = validate_output(DEFAULT_REFERENCE, SAMPLE_REQUESTS)
        self.assertEqual(result.issues, [])
        self.assertTrue(result.passed)
        self.assertEqual(result.request_count, len(self.requests))
        self.assertEqual(result.output_count, len(self.rows))

    def test_header_order_and_physical_column_count(self):
        header = ("allocations_json", "case_id", *OUTPUT_HEADER[2:])
        result = validate_output(self.write_output(header), SAMPLE_REQUESTS)
        self.assertTrue(any("expected header" in issue for issue in result.issues))
        with self.output.open("a", encoding="utf-8") as stream:
            stream.write("one-column-row\n")
        result = validate_output(self.output, SAMPLE_REQUESTS)
        self.assertTrue(any("expected 8 columns, got 1" in issue for issue in result.issues))

    def test_reports_missing_extra_and_duplicate_case_ids(self):
        missing = self.rows.pop()["case_id"]
        self.rows.append(self.rows[0].copy())
        extra = self.rows[0].copy()
        extra["case_id"] += "-unexpected"
        self.rows.append(extra)
        issues = "\n".join(self.validate_edit().issues)
        self.assertIn(f"{missing}: missing output case", issues)
        self.assertIn(f"{extra['case_id']}: unexpected output case", issues)
        self.assertIn(f"duplicate case_id {self.rows[0]['case_id']!r}", issues)

    def test_each_json_cell_requires_an_array_of_objects(self):
        row = self.rows[0]
        for column in JSON_COLUMNS:
            original = row[column]
            for invalid in ("", "null", "{}", "[0]", "[null]", "[[]]", "[false]", "[{}"):
                with self.subTest(column=column, invalid=invalid):
                    row[column] = invalid
                    self.assertTrue(
                        any(f" {column}:" in issue for issue in self.validate_edit().issues)
                    )
            row[column] = original

    def test_rejects_non_json_numbers_and_repeated_keys(self):
        row = self.rows[0]
        for invalid in ('[{"detail": NaN}]', '[{"detail": Infinity}]',
                        '[{"detail": "first", "detail": "second"}]'):
            with self.subTest(invalid=invalid):
                row["evidence_refs_json"] = invalid
                self.assertTrue(
                    any("evidence_refs_json:" in issue for issue in self.validate_edit().issues)
                )

    def test_required_keys_and_types_in_every_json_column(self):
        edits = (
            ("allocations_json", "scope", {"scope_id": 0}, "scope.scope_id"),
            ("decision_metrics_json", "primary", {"value": False}, "primary.value"),
            ("creative_recommendations_json", "element", None, "element"),
            ("comparisons_json", "arms", [False], "arms"),
            ("evidence_refs_json", "source_id", None, "source_id"),
        )
        for column, key, value, path in edits:
            with self.subTest(column=column):
                row, items, index = self.row_with_item(column)
                original = row[column]
                if value is None:
                    del items[index][key]
                else:
                    items[index][key] = value
                row[column] = json.dumps(items)
                self.assertTrue(
                    any(f"{column}[{index}].{path}:" in issue for issue in self.validate_edit().issues)
                )
                row[column] = original

    def test_pending_values_and_checks_must_be_null(self):
        column = "decision_metrics_json"
        row, items, index = self.row_with_item(
            column, lambda item: item["secondary"]["status"] == "pending"
        )
        items[index]["secondary"].update(value=0, meets_limit=True)
        row[column] = json.dumps(items)
        issues = "\n".join(self.validate_edit().issues)
        self.assertIn(f"{column}[{index}].secondary.value: must be null", issues)
        self.assertIn(f"{column}[{index}].secondary.meets_limit: must be null", issues)

    def test_confirmed_zero_cannot_be_replaced_with_null(self):
        column = "decision_metrics_json"
        row, items, index = self.row_with_item(
            column, lambda item: item["secondary"]["value"] == 0
        )
        items[index]["secondary"]["value"] = None
        row[column] = json.dumps(items)
        issues = "\n".join(self.validate_edit().issues)
        self.assertIn(f"{column}[{index}].secondary.value: must be a number", issues)

    def test_partial_projected_and_unavailable_statuses(self):
        column = "decision_metrics_json"
        row, items, index = self.row_with_item(column)
        item = items[index]
        item["primary"].update(status="unavailable", value=None)
        item["secondary"].update(status="partial_window", meets_limit=None)
        row[column] = json.dumps(items)
        self.assertTrue(self.validate_edit().passed)
        item["primary"].update(status="projected", value=1.5)
        row[column] = json.dumps(items)
        self.assertTrue(self.validate_edit().passed)

    def test_comparison_fields_depend_on_status_and_supplied_prices(self):
        column = "comparisons_json"
        row, items, index = self.row_with_item(column, lambda item: item["status"] == "analyzed")
        items[index]["comparison_id"] = None
        del items[index]["finding"]
        row[column] = json.dumps(items)
        row, items, index = self.row_with_item(column, lambda item: "estimated_cost_usd" in item)
        items[index]["comparison_id"] = "unexpected"
        del items[index]["decision_rule"]
        del items[index]["fits_budget"]
        row[column] = json.dumps(items)
        issues = "\n".join(self.validate_edit().issues)
        for expected in ("ID string for an analyzed comparison", ".finding: required field",
                         "null for a proposed comparison", ".decision_rule: required field",
                         ".fits_budget: required field"):
            self.assertIn(expected, issues)

    def test_priced_sample_requires_feasibility_even_when_all_fields_are_omitted(self):
        column = "comparisons_json"
        row, items, index = self.row_with_item(column, lambda item: "estimated_cost_usd" in item)
        for key in ("estimated_cost_usd", "available_for_test_usd", "fits_budget"):
            del items[index][key]
        row[column] = json.dumps(items)
        issues = "\n".join(self.validate_edit().issues)
        self.assertIn("needs a proposal with estimated_cost_usd, available_for_test_usd, fits_budget", issues)

    def test_test_result_deadline_is_distinct_from_the_decision_deadline(self):
        column = "comparisons_json"
        row, items, index = self.row_with_item(column, lambda item: item["status"] == "proposed")
        request = self.requests[row["case_id"]].copy()
        self.assertTrue(request["decision_deadline"])
        requests_csv = self.output.with_name("requests.csv")
        request["question"] += " Check whether both arms can settle by June 30."
        with requests_csv.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=request.keys(), lineterminator="\n")
            writer.writeheader()
            writer.writerow(request)
        self.rows = [row]
        result = validate_output(self.write_output(), requests_csv)
        self.assertTrue(any("needs a proposal with fits_deadline" in issue for issue in result.issues))
        items[index]["fits_deadline"] = True
        row[column] = json.dumps(items)
        self.assertTrue(validate_output(self.write_output(), requests_csv).passed)

    def test_budget_reconciliation_uses_exact_decimal_amounts(self):
        row = next(row for row in self.rows if len(json.loads(row["allocations_json"])) == 2)
        allocations = json.loads(row["allocations_json"])
        allocations[0]["allocation_usd"] = 0.1
        allocations[1]["allocation_usd"] = 0.2
        row["allocations_json"] = json.dumps(allocations)
        budget = Decimal(self.requests[row["case_id"]]["budget_usd"])
        row["unallocated_budget_usd"] = str(budget - Decimal("0.3"))
        self.assertTrue(self.validate_edit().passed)
        row["unallocated_budget_usd"] = str(budget - Decimal("0.29"))
        self.assertTrue(any("must equal request budget" in issue for issue in self.validate_edit().issues))

    def test_negative_or_non_numeric_amounts_are_rejected(self):
        row, items, index = self.row_with_item("allocations_json")
        row["unallocated_budget_usd"] = "-1"
        for value in (-1, True, "1"):
            with self.subTest(value=value):
                items[index]["allocation_usd"] = value
                row["allocations_json"] = json.dumps(items)
                issues = "\n".join(self.validate_edit().issues)
                self.assertIn(".allocation_usd: expected a positive number", issues)
                self.assertIn("unallocated_budget_usd: must be nonnegative", issues)


class SampleScorerTests(SampleFixture):
    def test_worked_sample_scores_one_hundred_percent(self):
        report = score_output(DEFAULT_REFERENCE)
        self.assertEqual(report.issues, [])
        self.assertEqual(report.exact_case_count, len(self.rows))
        self.assertEqual(dict(report.column_matches), dict.fromkeys(OUTPUT_HEADER, len(self.rows)))
        self.assertIn("100.00%", format_report(report))

    def test_normalizes_order_of_rows_and_object_keys_and_number_format(self):
        self.rows.reverse()
        for row in self.rows:
            for column in JSON_COLUMNS:
                row[column] = json.dumps(json.loads(row[column]), sort_keys=True)
            row["unallocated_budget_usd"] = format(Decimal(row["unallocated_budget_usd"]), ".2f")
        row, items, index = self.row_with_item("allocations_json")
        items[index]["allocation_usd"] = float(items[index]["allocation_usd"])
        row["allocations_json"] = json.dumps(items)
        self.assertEqual(self.score_edit().exact_case_count, len(self.rows))

    def test_diffs_null_zero_and_boolean_at_the_nested_paths(self):
        column = "decision_metrics_json"
        row, items, index = self.row_with_item(
            column, lambda item: item["secondary"]["status"] == "pending"
        )
        items[index]["secondary"].update(value=0, meets_limit=False)
        row[column] = json.dumps(items)
        report = self.score_edit()
        case = next(case for case in report.cases if case.case_id == row["case_id"])
        self.assertEqual(report.column_matches[column], len(self.rows) - 1)
        self.assertEqual(report.exact_case_count, len(self.rows) - 1)
        self.assertEqual(len(case.matched_columns), len(OUTPUT_HEADER) - 1)
        self.assertEqual(
            {diff.path: (diff.expected, diff.actual) for diff in case.differences},
            {f"{column}[{index}].secondary.value": (None, 0),
             f"{column}[{index}].secondary.meets_limit": (None, False)},
        )
        value_diff = next(diff for diff in case.differences if diff.path.endswith(".value"))
        self.assertIs(type(value_diff.actual), int)
        rendered = format_report(report)
        self.assertIn("expected  null", rendered)
        self.assertIn("actual    false", rendered)

    def test_array_order_and_boolean_vs_number_are_significant(self):
        row = next(row for row in self.rows if len(json.loads(row["allocations_json"])) > 1)
        row["allocations_json"] = json.dumps(list(reversed(json.loads(row["allocations_json"]))))
        column = "decision_metrics_json"
        metric_row, items, index = self.row_with_item(column, lambda item: item["secondary"]["meets_limit"] is True)
        items[index]["secondary"]["meets_limit"] = 1
        metric_row[column] = json.dumps(items)
        report = self.score_edit()
        case = next(case for case in report.cases if case.case_id == row["case_id"])
        self.assertNotIn("allocations_json", case.matched_columns)
        case = next(case for case in report.cases if case.case_id == metric_row["case_id"])
        diff = next(diff for diff in case.differences if diff.path.endswith(".meets_limit"))
        self.assertIs(diff.expected, True)
        self.assertIs(type(diff.actual), int)

    def test_missing_and_extra_cases_count_in_every_denominator(self):
        missing = self.rows.pop()
        extra = missing.copy()
        extra["case_id"] += "-unexpected"
        self.rows.append(extra)
        report = self.score_edit()
        status = {case.case_id: case.coverage_issue for case in report.cases if case.coverage_issue}
        self.assertEqual(status, {
            missing["case_id"]: "missing candidate case",
            extra["case_id"]: "unexpected candidate case",
        })
        self.assertEqual(len(report.cases), len(self.rows) + 1)
        self.assertEqual(dict(report.column_matches), dict.fromkeys(OUTPUT_HEADER, len(self.rows) - 1))

    def test_bad_candidate_cells_and_text_diffs_are_reported(self):
        row = self.rows[0]
        row["comparisons_json"] = "null"
        row["unallocated_budget_usd"] = "not a number"
        row["rationale"] += " Changed."
        case = next(case for case in self.score_edit().cases if case.case_id == row["case_id"])
        self.assertEqual({diff.column for diff in case.differences}, {
            "comparisons_json", "unallocated_budget_usd", "rationale",
        })
        self.assertIn("invalid candidate cell", case.differences[0].problem)
        self.assertEqual(case.differences[-1].actual, row["rationale"])


if __name__ == "__main__":
    unittest.main()
