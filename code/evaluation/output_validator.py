"""Validate a campaign plan CSV against its requests CSV."""

import argparse
import csv
import json
import re
from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction
from pathlib import Path


OUTPUT_HEADER = (
    "case_id",
    "allocations_json",
    "unallocated_budget_usd",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
    "rationale",
)
JSON_COLUMNS = tuple(column for column in OUTPUT_HEADER if column.endswith("_json"))
METRIC_STATUSES = {"confirmed", "pending", "unavailable", "partial_window", "projected"}
TEST_BUDGET_KEYS = ("estimated_cost_usd", "available_for_test_usd", "fits_budget")
DECIMAL_TEXT = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
TEST_PRICE = re.compile(
    r"\$\s*\d[\d,]*(?:\.\d+)?(?:-per-arm|\s+(?:of media\s+)?(?:per|for each)\s+arm\b)"
    r"|\bprice\s+the\s+(?:[\w-]+\s+){0,5}(?:test|experiment)\b"
    r"|\bsigned quote\b[^.!?]*\bsetup\b",
    re.IGNORECASE,
)
RESULT_DATE = (
    r"(?:\d{4}-\d{2}-\d{2}|(?:January|February|March|April|May|June|July|August|"
    r"September|October|November|December)\s+\d{1,2})"
)
TEST_RESULT_DEADLINE = re.compile(
    rf"\b(?:arms? can (?:report|settle)|(?:test )?results? (?:are )?(?:due|ready))\s+by\s+{RESULT_DATE}\b"
    rf"|\b{RESULT_DATE}\s+result deadline\b",
    re.IGNORECASE,
)
TEST_TERM = re.compile(r"\b(?:test|experiment|comparison|arms?)\b", re.IGNORECASE)


@dataclass
class CaseCSV:
    rows: dict[str, dict[str, str]] = field(default_factory=dict)
    issues: list[str] = field(default_factory=list)
    duplicates: set[str] = field(default_factory=set)


def read_case_csv(path: str | Path, *, output: bool) -> CaseCSV:
    result = CaseCSV()
    path = Path(path)
    try:
        with path.open(encoding="utf-8", newline="") as stream:
            reader = csv.reader(stream, strict=True)
            header = next(reader, [])
            if output and tuple(header) != OUTPUT_HEADER:
                result.issues.append(
                    f"{path}: expected header {','.join(OUTPUT_HEADER)}, got {','.join(header)}"
                )
            required = {"case_id"} if output else {"case_id", "budget_usd"}
            if missing := sorted(required.difference(header)):
                result.issues.append(f"{path}: missing columns {', '.join(missing)}")
                return result
            if len(header) != len(set(header)):
                result.issues.append(f"{path}: duplicate column names")
                return result

            for cells in reader:
                location = f"{path}, line {reader.line_num}"
                if len(cells) != len(header):
                    result.issues.append(
                        f"{location}: expected {len(header)} columns, got {len(cells)}"
                    )
                    continue
                row = dict(zip(header, cells))
                case_id = row["case_id"]
                if not case_id or case_id != case_id.strip():
                    result.issues.append(f"{location}: empty or whitespace-padded case_id")
                elif case_id in result.rows:
                    result.issues.append(f"{location}: duplicate case_id {case_id!r}")
                    result.duplicates.add(case_id)
                else:
                    result.rows[case_id] = row
    except (OSError, UnicodeError, csv.Error) as exc:
        result.issues.append(f"{path}: {exc}")
    return result


def _reject_constant(token):
    raise ValueError(f"{token} is not a JSON number")


def _unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key {key!r}")
        obj[key] = value
    return obj


def parse_json_cell(cell: str) -> list[dict]:
    value = json.loads(
        cell,
        parse_float=Decimal,
        parse_constant=_reject_constant,
        object_pairs_hook=_unique_object,
    )
    if not isinstance(value, list):
        raise ValueError("expected a JSON array of objects")
    for index, item in enumerate(value):
        if not isinstance(item, dict):
            raise ValueError(f"item [{index}] must be an object")
    return value


def parse_amount(text: str) -> Decimal:
    if not DECIMAL_TEXT.fullmatch(text):
        raise ValueError("expected a finite decimal amount")
    return Decimal(text)


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _number(value):
    return type(value) is int or (isinstance(value, Decimal) and value.is_finite())


def _nonnegative(value):
    return _number(value) and value >= 0


def _positive(value):
    return _number(value) and value > 0


def _count_or_null(value):
    return value is None or (type(value) is int and value >= 0)


def _text_array(value):
    return isinstance(value, list) and all(_text(item) for item in value)


@dataclass
class CaseValidation:
    case_id: str
    issues: list[str]

    def error(self, path, message):
        self.issues.append(f"{self.case_id} {path}: {message}")

    def fields(self, obj, path, required, optional=()):
        valid = {}
        for specifications, mandatory in ((required, True), (optional, False)):
            for key, predicate, description in specifications:
                key_path = f"{path}.{key}"
                if key not in obj:
                    if mandatory:
                        self.error(key_path, "required field is missing")
                elif predicate(obj[key]):
                    valid[key] = obj[key]
                else:
                    self.error(key_path, f"expected {description}")
        return valid

    def variant_scope(self, item, path):
        values = self.fields(item, path, (
            ("ad_variant_id", _text, "an ad ID string"),
            ("scope", lambda value: isinstance(value, dict), "an object"),
        ))
        if "scope" in values:
            self.fields(values["scope"], f"{path}.scope", (
                ("scope_id", _text, "a scope ID string"),
            ))

    def allocation(self, item, path):
        self.variant_scope(item, path)
        values = self.fields(item, path, (
            ("allocation_usd", _positive, "a positive number"),
        ))
        return values.get("allocation_usd")

    def metric(self, metric, path, *, secondary=False):
        required = (
            ("name", _text, "a metric name string"),
            ("value", lambda value: value is None or _number(value), "a number or null"),
            ("unit", _text, "a unit string"),
            ("status", lambda value: _text(value) and value in METRIC_STATUSES,
             "confirmed, pending, unavailable, partial_window, or projected"),
        )
        optional = ()
        if secondary:
            required += (
                ("operator", _text, "an operator string"),
                ("limit", _number, "a number"),
                ("meets_limit", lambda value: value is None or type(value) is bool,
                 "a boolean or null"),
            )
            optional = (
                ("numerator", _count_or_null, "a nonnegative integer or null"),
                ("denominator", _count_or_null, "a nonnegative integer or null"),
            )
        values = self.fields(metric, path, required, optional)
        status = values.get("status")
        value = values.get("value")
        if "value" in values:
            if status in {"pending", "unavailable"} and value is not None:
                self.error(f"{path}.value", f"must be null when status is {status}")
            if status in {"confirmed", "projected"} and value is None:
                self.error(f"{path}.value", f"must be a number when status is {status}; use 0 for a measured zero")
        if secondary:
            if "operator" in values and values["operator"] not in {"<=", ">="}:
                self.error(f"{path}.operator", "expected <= or >=")
            if "meets_limit" in values:
                passes = values["meets_limit"]
                if passes is not None and (
                    status in {"pending", "unavailable"} or ("value" in values and value is None)
                ):
                    self.error(f"{path}.meets_limit", "must be null without a usable value")
                if passes is None and status == "confirmed" and value is not None:
                    self.error(f"{path}.meets_limit", "must be a boolean for a confirmed value")
            if values.get("denominator") == 0 and value is not None:
                self.error(f"{path}.value", "must be null when the denominator is zero")
        return values

    def decision(self, item, path, request):
        self.variant_scope(item, path)
        values = self.fields(item, path, (
            ("primary", lambda value: isinstance(value, dict), "an object"),
            ("secondary", lambda value: isinstance(value, dict), "an object"),
        ), (
            ("spend_usd", _nonnegative, "a nonnegative number"),
            ("qualifying_outcomes", _count_or_null, "a nonnegative integer or null"),
        ))
        for key, mappings in (
            ("primary", (("name", "objective"),)),
            ("secondary", (
                ("name", "secondary_metric"), ("operator", "secondary_operator"),
                ("limit", "secondary_limit_pct"),
            )),
        ):
            if key not in values:
                continue
            metric_path = f"{path}.{key}"
            metric = self.metric(values[key], metric_path, secondary=key == "secondary")
            for metric_key, request_key in mappings:
                expected = request.get(request_key)
                if expected and metric_key in metric:
                    if metric_key == "limit":
                        expected = parse_amount(expected)
                    if metric[metric_key] != expected:
                        self.error(f"{metric_path}.{metric_key}", f"must match request {request_key} ({expected})")

    def creative(self, item, path):
        self.fields(item, path, (
            ("ad_variant_id", lambda value: value is None or _text(value), "an ad ID string or null"),
            ("element", _text, "a creative element string"),
            ("proposed_change", _text, "a change description string"),
        ), (
            ("reference", _text, "a reference string"),
            ("reason", _text, "a reason string"),
            ("source_id", _text, "a source ID string"),
        ))

    def comparison(self, item, path, balance):
        values = self.fields(item, path, (
            ("status", lambda value: _text(value) and value in {"analyzed", "proposed"},
             "analyzed or proposed"),
            ("comparison_id", lambda value: value is None or _text(value), "an ID string or null"),
            ("arms", _text_array, "an array of strings"),
            ("varied", _text_array, "an array of strings"),
            ("held_fixed", _text_array, "an array of strings"),
        ), (
            ("fits_deadline", lambda value: type(value) is bool, "a boolean"),
        ))
        status = values.get("status")
        if status == "analyzed":
            self.fields(item, path, (("finding", _text, "a finding string"),))
            if "comparison_id" in values and values["comparison_id"] is None:
                self.error(f"{path}.comparison_id", "must be an ID string for an analyzed comparison")
        if status == "proposed":
            self.fields(item, path, (("decision_rule", _text, "a decision rule string"),))
            if values.get("comparison_id") is not None:
                self.error(f"{path}.comparison_id", "must be null for a proposed comparison")
        if any(key in item for key in TEST_BUDGET_KEYS):
            costs = self.fields(item, path, (
                ("estimated_cost_usd", _nonnegative, "a nonnegative number"),
                ("available_for_test_usd", _nonnegative, "a nonnegative number"),
                ("fits_budget", lambda value: type(value) is bool, "a boolean"),
            ))
            available = costs.get("available_for_test_usd")
            if available is not None and balance is not None and available != balance:
                self.error(f"{path}.available_for_test_usd", "must equal the unallocated rollout budget")
            if len(costs) == len(TEST_BUDGET_KEYS):
                fits = costs["estimated_cost_usd"] <= available
                if costs["fits_budget"] != fits:
                    self.error(f"{path}.fits_budget", "must agree with the estimated cost and available budget")

    def requested_feasibility(self, items, question):
        # Requests have prose rather than dedicated test price and result date columns.
        # Recognize explicit patterns from the release, not the general decision deadline.
        if not TEST_TERM.search(question):
            return
        required = []
        if TEST_PRICE.search(question):
            required.extend(TEST_BUDGET_KEYS)
        if TEST_RESULT_DEADLINE.search(question):
            required.append("fits_deadline")
        if not required:
            return
        proposals = [item for item in items if item.get("status") == "proposed"]
        closest = max(proposals, key=lambda item: sum(key in item for key in required), default={})
        if missing := [key for key in required if key not in closest]:
            self.error("comparisons_json", f"the requested test needs a proposal with {', '.join(missing)}")

    def evidence(self, item, path):
        self.fields(item, path, (
            ("source_id", _text, "a source ID string"),
            ("detail", _text, "an evidence detail string"),
        ))

    def check_row(self, row, request, budget):
        balance = None
        if "unallocated_budget_usd" in row:
            try:
                balance = parse_amount(row["unallocated_budget_usd"])
                if balance < 0:
                    raise ValueError("must be nonnegative")
            except (ValueError, ArithmeticError) as exc:
                balance = None
                self.error("unallocated_budget_usd", str(exc))
        if "rationale" in row and not _text(row["rationale"]):
            self.error("rationale", "must contain text")
        allocations = None
        for column in JSON_COLUMNS:
            if column not in row:
                continue
            cell = row[column]
            try:
                if "\n" in cell or "\r" in cell:
                    raise ValueError("JSON cell must be on one line")
                items = parse_json_cell(cell)
            except (ValueError, ArithmeticError, RecursionError) as exc:
                self.error(column, str(exc))
                continue
            if column == "allocations_json":
                allocations = []
            if column == "comparisons_json":
                self.requested_feasibility(items, request.get("question", ""))
            for index, item in enumerate(items):
                path = f"{column}[{index}]"
                if column == "allocations_json":
                    allocations.append(self.allocation(item, path))
                elif column == "decision_metrics_json":
                    self.decision(item, path, request)
                elif column == "creative_recommendations_json":
                    self.creative(item, path)
                elif column == "comparisons_json":
                    self.comparison(item, path, balance)
                else:
                    self.evidence(item, path)
        if budget is not None and balance is not None and allocations is not None:
            if all(amount is not None for amount in allocations):
                total = sum(map(Fraction, allocations), Fraction(balance))
                if total != Fraction(budget):
                    self.error(
                        "budget",
                        f"allocations {', '.join(map(str, allocations)) or '0'} plus "
                        f"unallocated {balance} must equal request budget {budget}",
                    )


@dataclass
class ValidationResult:
    request_count: int
    output_count: int
    issues: list[str]

    @property
    def passed(self) -> bool:
        return not self.issues


def validate_output(
    output_csv: str | Path, requests_csv: str | Path, *, strict: bool = False
) -> ValidationResult:
    """Check output structure, coverage, types, and exact budget reconciliation."""
    requests = read_case_csv(requests_csv, output=False)
    output = read_case_csv(output_csv, output=True)
    issues = requests.issues + output.issues
    if strict:
        try:
            contents = Path(output_csv).read_bytes()
        except OSError:
            pass  # The CSV reader already reports an unreadable file.
        else:
            if b"\r" in contents:
                issues.append(f"{output_csv}: strict mode requires LF line endings (found CR)")
            elif contents and not contents.endswith(b"\n"):
                issues.append(f"{output_csv}: strict mode requires a final LF")
    for case_id in sorted(requests.rows.keys() - output.rows.keys()):
        issues.append(f"{case_id}: missing output case")
    for case_id in sorted(output.rows.keys() - requests.rows.keys()):
        issues.append(f"{case_id}: unexpected output case")

    budgets = {}
    for case_id, request in requests.rows.items():
        try:
            budget = parse_amount(request["budget_usd"])
            if budget < 0:
                raise ValueError("must be nonnegative")
            budgets[case_id] = budget
        except (ValueError, ArithmeticError) as exc:
            issues.append(f"{case_id} request budget_usd: {exc}")
        if request.get("secondary_limit_pct"):
            try:
                parse_amount(request["secondary_limit_pct"])
            except (ValueError, ArithmeticError) as exc:
                issues.append(f"{case_id} request secondary_limit_pct: {exc}")
                request["secondary_limit_pct"] = ""

    for case_id, row in output.rows.items():
        CaseValidation(case_id, issues).check_row(
            row, requests.rows.get(case_id, {}), budgets.get(case_id)
        )
    return ValidationResult(len(requests.rows), len(output.rows), issues)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output_csv", type=Path)
    parser.add_argument("requests_csv", type=Path)
    parser.add_argument("--strict", action="store_true", help="require LF endings in the output CSV")
    args = parser.parse_args()
    result = validate_output(args.output_csv, args.requests_csv, strict=args.strict)
    if result.passed:
        print(f"PASS  {result.output_count} output rows match {result.request_count} requests.")
        return 0
    print(f"FAIL  {len(result.issues)} issue(s)")
    for issue in result.issues:
        print(f"- {issue}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
