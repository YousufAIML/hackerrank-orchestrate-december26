"""Check the structured scorer and strict CSV option against sample-based files."""

import json

from output_validator import OUTPUT_HEADER, validate_output
from sample_scorer import DEFAULT_REFERENCE, format_report, score_output
from test_phase0 import SAMPLE_REQUESTS, SampleFixture


class StrictOutputTests(SampleFixture):
    def test_shipped_sample_is_lenient_only(self):
        self.assertTrue(validate_output(DEFAULT_REFERENCE, SAMPLE_REQUESTS).passed)
        strict = validate_output(DEFAULT_REFERENCE, SAMPLE_REQUESTS, strict=True)
        self.assertFalse(strict.passed)
        self.assertTrue(any("found CR" in issue for issue in strict.issues))

    def test_strict_accepts_lf_and_requires_the_final_lf(self):
        self.write_output()
        self.assertTrue(validate_output(self.output, SAMPLE_REQUESTS, strict=True).passed)
        self.output.write_bytes(self.output.read_bytes().removesuffix(b"\n"))
        self.assertTrue(validate_output(self.output, SAMPLE_REQUESTS).passed)
        self.assertTrue(any(
            "final LF" in issue for issue in validate_output(self.output, SAMPLE_REQUESTS, strict=True).issues
        ))


class StructuredScoreTests(SampleFixture):
    def test_structured_sample_scores_full_credit_in_both_orders(self):
        report = score_output(DEFAULT_REFERENCE, structured=True)
        self.assertEqual(report.exact_case_count, len(self.rows))
        self.assertEqual(report.unordered_exact_case_count, len(self.rows))
        text = format_report(report)
        self.assertIn("precision 100.00%, recall 100.00%", text)
        self.assertIn("order-insensitive", text)

    def test_reversed_arrays_affect_only_the_ordered_score(self):
        row = next(row for row in self.rows if len(json.loads(row["allocations_json"])) > 1)
        for column in ("allocations_json", "decision_metrics_json", "evidence_refs_json"):
            row[column] = json.dumps(list(reversed(json.loads(row[column]))))
        for structured in (False, True):
            with self.subTest(structured=structured):
                report = score_output(self.write_output(), structured=structured)
                self.assertEqual(report.exact_case_count, len(self.rows) - 1)
                self.assertEqual(report.unordered_exact_case_count, len(self.rows))

    def test_exact_structured_fields_and_other_metadata(self):
        row, items, index = self.row_with_item("decision_metrics_json")
        item = items[index]
        item["primary"]["name"] = "alternative label"
        item["secondary"].update(
            value=0, status="pending", meets_limit=not item["secondary"]["meets_limit"]
        )
        row["decision_metrics_json"] = json.dumps(items)
        booked, allocations, booking_index = self.row_with_item("allocations_json")
        allocations[booking_index]["allocation_usd"] += 1
        booked["allocations_json"] = json.dumps(allocations)
        booked["unallocated_budget_usd"] = str(int(booked["unallocated_budget_usd"]) - 1)
        comparison_row, comparisons, comp_index = self.row_with_item(
            "comparisons_json", lambda item: "fits_budget" in item
        )
        comparisons[comp_index].update(
            status="analyzed", comparison_id="comparison-example", fits_deadline=False
        )
        comparisons[comp_index]["fits_budget"] = not comparisons[comp_index]["fits_budget"]
        comparison_row["comparisons_json"] = json.dumps(comparisons)
        report = score_output(self.write_output(), structured=True)
        paths = {diff.path for case in report.cases for diff in case.differences}
        for key in ("value", "status", "meets_limit"):
            self.assertIn(f"decision_metrics_json[{index}].secondary.{key}", paths)
        self.assertNotIn(f"decision_metrics_json[{index}].primary.name", paths)
        self.assertIn(f"allocations_json[{booking_index}].allocation_usd", paths)
        self.assertIn("unallocated_budget_usd", paths)
        for key in ("status", "comparison_id", "fits_budget", "fits_deadline"):
            self.assertIn(f"comparisons_json[{comp_index}].{key}", paths)

    def test_all_requested_text_fields_use_digit_and_id_retention(self):
        # Use real rows with controlled text so the expected tokens are explicit.
        expected = "The check for ad_007 cost $1,020.00 and reached 5.5%."
        paraphrase = "At 5.50 percent, ad_007 used 1020 dollars."
        missing = "At 5.5 percent, ad_0070 used 102 dollars."
        row = self.rows[0]
        row["rationale"] = expected
        edited = []
        for column, key in (
            ("comparisons_json", "finding"),
            ("creative_recommendations_json", "proposed_change"),
            ("creative_recommendations_json", "reason"),
            ("evidence_refs_json", "detail"),
        ):
            selected, items, index = self.row_with_item(column, lambda item: key in item)
            items[index][key] = expected
            selected[column] = json.dumps(items)
            edited.append((selected, column, key, index))
        reference = self.write_output().with_name("reference.csv")
        self.output.replace(reference)
        for replacement in (paraphrase, missing):
            with self.subTest(replacement=replacement):
                row["rationale"] = replacement
                for selected, column, key, index in edited:
                    items = json.loads(selected[column])
                    items[index][key] = replacement
                    selected[column] = json.dumps(items)
                report = score_output(self.write_output(), reference, structured=True)
                paths = {diff.path.rsplit(".", 1)[0] for case in report.cases for diff in case.differences}
                if replacement == paraphrase:
                    self.assertEqual(report.exact_case_count, len(self.rows))
                else:
                    self.assertIn("rationale", paths)
                    self.assertTrue(any(path.endswith(".finding") for path in paths))
                    self.assertTrue(any(path.endswith(".proposed_change") for path in paths))
                    self.assertTrue(any(path.endswith(".reason") for path in paths))
                    self.assertTrue(any(path.endswith(".detail") for path in paths))
                    self.assertIn("missing reference IDs", format_report(report))

    def test_evidence_overlap_counts_sets_and_reports_false_positives(self):
        row, items, _ = self.row_with_item("evidence_refs_json")
        sources = {item["source_id"] for item in items}
        removed = items[0]["source_id"]
        items = [item for item in items if item["source_id"] != removed]
        items.append({"source_id": removed + "-extra", "detail": "Added."})
        items.append(items[-1].copy())
        row["evidence_refs_json"] = json.dumps(items)
        report = score_output(self.write_output(), structured=True)
        case = next(case for case in report.cases if case.case_id == row["case_id"])
        self.assertEqual(case.evidence.expected, sources)
        self.assertEqual(case.evidence.common, len(sources) - 1)
        self.assertEqual(len(case.evidence.actual), len(sources))
        percentage = (len(sources) - 1) / len(sources)
        self.assertIn(f"precision {percentage:.2%}, recall {percentage:.2%}", format_report(report))
        self.assertEqual(len(case.matched_columns), len(OUTPUT_HEADER) - 1)


class ReferenceSplitTests(SampleFixture):
    def test_split_uses_sorted_reference_ids_in_both_scoring_modes(self):
        ids = sorted(row["case_id"] for row in self.rows)
        self.rows.reverse()
        reference = self.write_output().with_name("reordered-reference.csv")
        self.output.replace(reference)
        for structured in (False, True):
            with self.subTest(structured=structured):
                report = score_output(DEFAULT_REFERENCE, reference, structured=structured)
                self.assertEqual(report.development_ids, tuple(ids[:27]))
                self.assertEqual(report.holdout_ids, tuple(ids[27:]))
                text = format_report(report)
                self.assertIn("Development (27 reference cases)\nExact cases  ordered 27/27", text)
                self.assertIn("Holdout (10 reference cases)\nExact cases  ordered 10/10", text)

    def test_missing_holdout_case_scores_zero_without_moving_the_split(self):
        ids = sorted(row["case_id"] for row in self.rows)
        missing = ids[27]
        row = next(row for row in self.rows if row["case_id"] == missing)
        row["case_id"] += "-candidate-only"
        report = score_output(self.write_output(), structured=True)
        self.assertEqual(report.holdout_ids, tuple(ids[27:]))
        self.assertNotIn(row["case_id"], report.development_ids + report.holdout_ids)
        text = format_report(report)
        self.assertIn("Development (27 reference cases)\nExact cases  ordered 27/27", text)
        self.assertIn("Holdout (10 reference cases)\nExact cases  ordered 9/10", text)
        self.assertIn("Candidate-only cases  1 (counted in overall accuracy)", text)
        self.assertIn(f"{missing} [holdout]", text)
