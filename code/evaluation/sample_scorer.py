"""Score CSV cells against the worked sample and show field-level differences."""

import argparse
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

from output_validator import (
    JSON_COLUMNS,
    OUTPUT_HEADER,
    parse_amount,
    parse_json_cell,
    read_case_csv,
)


DEFAULT_REFERENCE = Path(__file__).resolve().parents[2] / "dataset" / "sample_output.csv"
DEVELOPMENT_CASE_COUNT = 27
MISSING = object()
ID_TOKEN = re.compile(r"(?<![\w-])[A-Za-z][A-Za-z0-9-]*_\d+(?:_[A-Za-z0-9]+)*(?!\w)")
NUMBER_TOKEN = re.compile(r"(?<![\w.])[-+]?(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|\.\d+)")


@dataclass
class Difference:
    column: str
    path: str
    expected: object
    actual: object
    problem: str = ""


@dataclass
class TextCoverage:
    numbers: set[Decimal]
    ids: set[str]
    missing_numbers: set[Decimal]
    missing_ids: set[str]


@dataclass
class EvidenceOverlap:
    expected: set[str]
    actual: set[str]

    @property
    def common(self) -> int:
        return len(self.expected & self.actual)


@dataclass
class CaseScore:
    case_id: str
    matched_columns: list[str] = field(default_factory=list)
    differences: list[Difference] = field(default_factory=list)
    coverage_issue: str = ""
    evidence: EvidenceOverlap | None = None
    text_checks: list[TextCoverage] = field(default_factory=list)

    @property
    def exact(self) -> bool:
        return len(self.matched_columns) == len(OUTPUT_HEADER)


@dataclass
class ScoreReport:
    cases: list[CaseScore]
    issues: list[str]
    unordered_cases: list[CaseScore]
    structured: bool = False
    reference_case_ids: tuple[str, ...] = ()

    @property
    def development_ids(self) -> tuple[str, ...]:
        return self.reference_case_ids[:DEVELOPMENT_CASE_COUNT]

    @property
    def holdout_ids(self) -> tuple[str, ...]:
        return self.reference_case_ids[DEVELOPMENT_CASE_COUNT:]

    @property
    def column_matches(self) -> Counter:
        return Counter(column for case in self.cases for column in case.matched_columns)

    @property
    def exact_case_count(self) -> int:
        return sum(case.exact for case in self.cases)

    @property
    def unordered_column_matches(self) -> Counter:
        return Counter(column for case in self.unordered_cases for column in case.matched_columns)

    @property
    def unordered_exact_case_count(self) -> int:
        return sum(case.exact for case in self.unordered_cases)


def _child_path(path, key):
    if key.isidentifier():
        return f"{path}.{key}"
    return f"{path}[{json.dumps(key, ensure_ascii=False)}]"


def _sort_key(value):
    if isinstance(value, dict):
        return "object", tuple((key, _sort_key(value[key])) for key in sorted(value))
    if isinstance(value, list):
        return "array", tuple(sorted(map(_sort_key, value)))
    if type(value) in (int, Decimal):
        return "number", value
    return type(value).__name__, value


def _json_differences(column, path, expected, actual, *, ordered=True):
    if isinstance(expected, dict) and isinstance(actual, dict):
        for key in sorted(expected.keys() | actual.keys()):
            yield from _json_differences(
                column, _child_path(path, key), expected.get(key, MISSING),
                actual.get(key, MISSING), ordered=ordered,
            )
        return
    if isinstance(expected, list) and isinstance(actual, list):
        if not ordered:
            expected = sorted(expected, key=_sort_key)
            actual = sorted(actual, key=_sort_key)
        for index in range(max(len(expected), len(actual))):
            left = expected[index] if index < len(expected) else MISSING
            right = actual[index] if index < len(actual) else MISSING
            yield from _json_differences(column, f"{path}[{index}]", left, right, ordered=ordered)
        return

    numbers = (int, Decimal)
    same_type = type(expected) is type(actual)
    both_numbers = type(expected) in numbers and type(actual) in numbers
    if not (same_type or both_numbers) or expected != actual:
        yield Difference(column, path, expected, actual)


def _text_tokens(value):
    if not isinstance(value, str):
        return set(), set()
    ids = set(ID_TOKEN.findall(value))
    numbers = {
        Decimal(token.replace(",", "")) for token in NUMBER_TOKEN.findall(ID_TOKEN.sub(" ", value))
    }
    return numbers, ids


def _check_text(case, column, path, expected, actual):
    numbers, ids = _text_tokens(expected)
    new_numbers, new_ids = _text_tokens(actual)
    coverage = TextCoverage(numbers, ids, numbers - new_numbers, ids - new_ids)
    if isinstance(expected, str):
        case.text_checks.append(coverage)
    for label, required, found, missing in (
        ("numbers", numbers, new_numbers, coverage.missing_numbers),
        ("IDs", ids, new_ids, coverage.missing_ids),
    ):
        if missing:
            yield Difference(column, f"{path}.{label}", sorted(required), sorted(found),
                             f"missing reference {label}: {_display(sorted(missing))}")


def _project(item, keys):
    return {key: item[key] for key in keys if key in item}


def _decision_metric(item):
    result = _project(item, ("ad_variant_id", "scope"))
    if isinstance(result.get("scope"), dict):
        result["scope"] = _project(result["scope"], ("scope_id",))
    for metric, keys in (
        ("primary", ("value", "status")), ("secondary", ("value", "status", "meets_limit"))
    ):
        if metric in item:
            value = item[metric]
            result[metric] = _project(value, keys) if isinstance(value, dict) else value
    return result


def _structured_fields(column, item):
    if column == "decision_metrics_json":
        return _decision_metric(item)
    if column == "comparisons_json":
        return _project(item, ("status", "comparison_id", "fits_budget", "fits_deadline"))
    return {}


def _item_differences(case, column, path, expected, actual):
    yield from _json_differences(
        column, path, _structured_fields(column, expected), _structured_fields(column, actual)
    )
    for key in {
        "comparisons_json": ("finding",),
        "creative_recommendations_json": ("proposed_change", "reason"),
    }.get(column, ()):
        yield from _check_text(case, column, f"{path}.{key}", expected.get(key), actual.get(key))


def _unordered_pairs(column, expected, actual):
    # Match fully compatible items first. A candidate with extra text tokens
    # can match more than one reference, so greedy pairing can miss a match.
    compatible = {
        index: [
            other for other, right in enumerate(actual)
            if not list(_item_differences(CaseScore(""), column, column, left, right))
        ]
        for index, left in enumerate(expected)
    }
    assigned = {}

    def assign(index, visited):
        for other in compatible[index]:
            if other not in visited:
                visited.add(other)
                if other not in assigned or assign(assigned[other], visited):
                    assigned[other] = index
                    return True
        return False

    for index in compatible:
        assign(index, set())
    matched = {left: right for right, left in assigned.items()}
    unused = [index for index in range(len(actual)) if index not in assigned]
    for index, left in enumerate(expected):
        if index in matched:
            yield left, actual[matched[index]]
        elif unused:
            yield left, actual[unused.pop(0)]
        else:
            yield left, MISSING
    for index in unused:
        yield MISSING, actual[index]


def _evidence_by_id(items):
    grouped = {}
    for item in items:
        source = item.get("source_id")
        if isinstance(source, str) and source:
            grouped.setdefault(source, [])
            if isinstance(item.get("detail"), str):
                grouped[source].append(item["detail"])
    return grouped


def _evidence_ids(row):
    if row is not None and "evidence_refs_json" in row:
        try:
            return set(_evidence_by_id(parse_json_cell(row["evidence_refs_json"])))
        except (ValueError, ArithmeticError, RecursionError):
            pass
    return set()


def _structured_differences(case, column, expected, actual, ordered):
    if column == "rationale":
        yield from _check_text(case, column, column, expected, actual)
    elif column == "evidence_refs_json":
        left = _evidence_by_id(expected)
        right = _evidence_by_id(actual)
        if left.keys() != right.keys():
            yield Difference(column, f"{column}.source_ids", sorted(left), sorted(right))
        elif ordered:
            left_order = [item.get("source_id", MISSING) for item in expected]
            right_order = [item.get("source_id", MISSING) for item in actual]
            yield from _json_differences(column, f"{column}.source_id_order", left_order, right_order)
        for source, texts in left.items():
            path = f"{column}[{json.dumps(source, ensure_ascii=False)}].detail"
            yield from _check_text(case, column, path, " ".join(texts), " ".join(right.get(source, ())))
    elif column in {"decision_metrics_json", "comparisons_json", "creative_recommendations_json"}:
        pairs = (
            ((expected[i] if i < len(expected) else MISSING, actual[i] if i < len(actual) else MISSING)
             for i in range(max(len(expected), len(actual))))
            if ordered else _unordered_pairs(column, expected, actual)
        )
        for index, (left, right) in enumerate(pairs):
            path = f"{column}[{index}]"
            if left is MISSING or right is MISSING:
                yield Difference(column, path, left, right)
                if left is not MISSING:
                    yield from _item_differences(case, column, path, left, {})
            else:
                yield from _item_differences(case, column, path, left, right)
    else:
        yield from _json_differences(column, column, expected, actual, ordered=ordered)


def _compare_cell(case, column, expected, actual, *, structured, ordered):
    if expected is MISSING or actual is MISSING:
        return [Difference(column, column, expected, actual)]
    if column in JSON_COLUMNS:
        parse = parse_json_cell
    elif column == "unallocated_budget_usd":
        parse = parse_amount
    elif structured and column == "rationale":
        return list(_check_text(case, column, column, expected, actual))
    else:
        return [] if expected == actual else [Difference(column, column, expected, actual)]

    try:
        left = parse(expected)
    except (ValueError, ArithmeticError, RecursionError) as exc:
        return [Difference(column, column, expected, actual, f"invalid reference cell: {exc}")]
    try:
        right = parse(actual)
    except (ValueError, ArithmeticError, RecursionError) as exc:
        return [Difference(column, column, expected, actual, f"invalid candidate cell: {exc}")]
    if structured:
        return list(_structured_differences(case, column, left, right, ordered))
    return list(_json_differences(column, column, left, right, ordered=ordered))


def score_output(
    output_csv: str | Path, reference_csv: str | Path = DEFAULT_REFERENCE, *, structured: bool = False
) -> ScoreReport:
    """Compare by ID, with development and holdout split by sorted reference IDs."""
    reference = read_case_csv(reference_csv, output=True)
    output = read_case_csv(output_csv, output=True)
    cases = []
    unordered_cases = []
    for case_id in sorted(reference.rows.keys() | output.rows.keys()):
        expected = reference.rows.get(case_id)
        actual = output.rows.get(case_id)
        evidence = EvidenceOverlap(_evidence_ids(expected), _evidence_ids(actual)) if structured else None
        for ordered, scores in ((True, cases), (False, unordered_cases)):
            case = CaseScore(case_id, evidence=evidence)
            scores.append(case)
            if expected is None:
                case.coverage_issue = "unexpected candidate case"
            elif actual is None:
                case.coverage_issue = "missing candidate case"
            elif case_id in reference.duplicates or case_id in output.duplicates:
                case.coverage_issue = "duplicate case ID"
            else:
                for column in OUTPUT_HEADER:
                    differences = _compare_cell(
                        case, column, expected.get(column, MISSING), actual.get(column, MISSING),
                        structured=structured, ordered=ordered,
                    )
                    if differences:
                        case.differences.extend(differences)
                    else:
                        case.matched_columns.append(column)
    return ScoreReport(
        cases, reference.issues + output.issues, unordered_cases,
        structured=structured, reference_case_ids=tuple(sorted(reference.rows)),
    )


def _accuracy(matches, total):
    return f"{matches}/{total} ({matches / total:.2%})" if total else "0/0 (n/a)"


def _display(value):
    if value is MISSING:
        return "<missing>"
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, list):
        return "[" + ", ".join(map(_display, value)) + "]"
    if isinstance(value, dict):
        return "{" + ", ".join(f"{_display(k)}: {_display(v)}" for k, v in value.items()) + "}"
    return json.dumps(value, ensure_ascii=False)


def _overlap(known, provided, common):
    precision = f"{common / provided:.2%}" if provided else ("100.00%" if not known else "n/a")
    recall = f"{common / known:.2%}" if known else "100.00%"
    return f"precision {precision}, recall {recall} ({common} shared, {provided} candidate, {known} reference)"


def _text_summary(checks):
    numbers = sum(len(check.numbers) for check in checks)
    missing_numbers = sum(len(check.missing_numbers) for check in checks)
    ids = sum(len(check.ids) for check in checks)
    missing_ids = sum(len(check.missing_ids) for check in checks)
    return f"numbers {_accuracy(numbers - missing_numbers, numbers)}, IDs {_accuracy(ids - missing_ids, ids)}"


def _render_differences(lines, case, label):
    for diff in case.differences:
        if diff.problem:
            lines.append(f"    {label}{diff.path}  {diff.problem}")
        else:
            lines.append(f"    {label}{diff.path}")
        lines.append(f"      expected  {_display(diff.expected)}")
        lines.append(f"      actual    {_display(diff.actual)}")


def _render_summary(lines, cases, unordered_cases, structured):
    matches = Counter(column for case in cases for column in case.matched_columns)
    unordered = Counter(column for case in unordered_cases for column in case.matched_columns)
    total = len(cases)
    lines.extend((
        f"Exact cases  ordered {_accuracy(sum(case.exact for case in cases), total)}"
        f"  |  order-insensitive {_accuracy(sum(case.exact for case in unordered_cases), total)}",
        f"All cells    ordered {_accuracy(sum(matches.values()), total * len(OUTPUT_HEADER))}"
        f"  |  order-insensitive {_accuracy(sum(unordered.values()), total * len(OUTPUT_HEADER))}",
        "",
        "Per-column accuracy",
    ))
    lines.extend(
        f"  {column:<32} ordered {_accuracy(matches[column], total)}"
        f"  |  order-insensitive {_accuracy(unordered[column], total)}"
        for column in OUTPUT_HEADER
    )
    if structured and cases:
        evidence = [case.evidence for case in cases if case.evidence is not None]
        lines.extend((
            "",
            "Evidence source ID overlap  " + _overlap(
                sum(len(item.expected) for item in evidence),
                sum(len(item.actual) for item in evidence),
                sum(item.common for item in evidence),
            ),
            "Reference text on paired cases  ordered " + _text_summary(
                [check for case in cases for check in case.text_checks]
            ),
            "Reference text on paired cases  order-insensitive " + _text_summary(
                [check for case in unordered_cases for check in case.text_checks]
            ),
        ))


def format_report(report: ScoreReport) -> str:
    """Render overall and split accuracy, with one set of diffs per case."""
    lines = ["Structured scoring" if report.structured else "Exact scoring"]
    _render_summary(lines, report.cases, report.unordered_cases, report.structured)
    lines.extend(("", f"Split rule  First {DEVELOPMENT_CASE_COUNT} sorted reference IDs for development"
                  ", remaining reference IDs for holdout."))
    ordered = {case.case_id: case for case in report.cases}
    unordered = {case.case_id: case for case in report.unordered_cases}
    membership = {}
    for label, ids in (("Development", report.development_ids), ("Holdout", report.holdout_ids)):
        membership.update((case_id, label.lower()) for case_id in ids)
        lines.extend(("", f"{label} ({len(ids)} reference cases)"))
        _render_summary(
            lines, [ordered[case_id] for case_id in ids], [unordered[case_id] for case_id in ids],
            report.structured,
        )
    if extra_count := len(ordered.keys() - membership.keys()):
        lines.extend(("", f"Candidate-only cases  {extra_count} (counted in overall accuracy)"))
    lines.extend(("", "Per-case accuracy"))
    for case, alternate in zip(report.cases, report.unordered_cases):
        lines.append(
            f"  {case.case_id} [{membership.get(case.case_id, 'outside reference')}]"
            f"  ordered {_accuracy(len(case.matched_columns), len(OUTPUT_HEADER))}"
            f"  |  order-insensitive {_accuracy(len(alternate.matched_columns), len(OUTPUT_HEADER))}"
        )
        if case.evidence is not None:
            evidence = case.evidence
            lines.append("    evidence IDs  " + _overlap(len(evidence.expected), len(evidence.actual), evidence.common))
        if case.coverage_issue:
            lines.append(f"    {case.coverage_issue}")
        _render_differences(lines, case, "ordered " if case.differences != alternate.differences else "")
        if case.differences != alternate.differences:
            _render_differences(lines, alternate, "order-insensitive ")
    if report.issues:
        lines.extend(("", "CSV input issues", *(f"  {issue}" for issue in report.issues)))
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output_csv", type=Path)
    parser.add_argument("--reference", type=Path, default=DEFAULT_REFERENCE)
    parser.add_argument("--structured", action="store_true",
                        help="score selected fields, evidence ID overlap, and reference text token coverage")
    args = parser.parse_args()
    report = score_output(args.output_csv, args.reference, structured=args.structured)
    print(format_report(report))
    if report.issues:
        return 2
    return int(not report.cases or report.exact_case_count != len(report.cases))


if __name__ == "__main__":
    raise SystemExit(main())
