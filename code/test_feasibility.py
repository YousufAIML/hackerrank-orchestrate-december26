"""Conservative, request-cited two-arm experiment cost and timing."""
import re
from datetime import date, timedelta
from decimal import Decimal
from metrics import sum_decimal_exact
from data import current_ad_limits, visible_as_of

PRICE = re.compile(r"\$\s*([0-9]+(?:\.[0-9]+)?)\s*(?:-\s*per\s*-\s*arm|(?:of\s+media\s+)?(?:per|for\s+each)\s+arm)", re.I)
FEE = re.compile(r"\$\s*([0-9]+(?:\.[0-9]+)?)\s*(?:one[- ]time\s+)?(?:setup|platform)\s+fee", re.I)
SETUP_ONCE = re.compile(r"\bsetup\b[^.]{0,30}?\$\s*([0-9]+(?:\.[0-9]+)?)\s+once\b", re.I)
DAY = re.compile(r"\b([0-9]+)\s*(?:day|days)\s+(?:of\s+)?(delivery|reporting|report|settlement)", re.I)
DATE = re.compile(r"\b(?:results?|arms?)\s+(?:due|ready|report|settle)\s+by\s+(\d{4}-\d{2}-\d{2})\b", re.I)
PROPOSAL = re.compile(r"\b(?:propose|proposal|recommend|draft|sketch|design|plan|reserve)\b[^.!?]{0,110}\b(?:test|experiment|comparison)\b|\b(?:test|experiment)\b[^.!?]{0,90}\b(?:propose|recommend|draft|sketch|design)\b|\b(?:follow-up|followup)\b[^.!?]{0,100}\bisolate\b|\btestable sentence\b", re.I)
MONTH_DATE = re.compile(r"\b(January|February|March|April|May|June|July|August|September|October|November|December)\s+(\d{1,2})\b", re.I)
MONTHS = {name.lower(): index for index, name in enumerate(
    ("January", "February", "March", "April", "May", "June", "July", "August",
     "September", "October", "November", "December"), 1)}
WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7}


def _dated(text, as_of):
    iso = re.search(r"\b\d{4}-\d{2}-\d{2}\b", text)
    if iso:
        return date.fromisoformat(iso.group())
    human = MONTH_DATE.search(text)
    if human:
        result = date(as_of.year, MONTHS[human.group(1).lower()], int(human.group(2)))
        return result if result >= as_of else date(as_of.year + 1, result.month, result.day)
    return None


def _signed_test_note(evidence, question):
    if evidence is None or not re.search(r"\bsigned\b[^.!?]{0,90}\b(?:quote|note)\b", question, re.I):
        return None
    rows = [row for _, revisions in current_ad_limits(evidence) for row in revisions
            if row.reason and "signed" in row.reason.lower() and
            ("test slot" in row.reason.lower() or "experiment" in row.reason.lower() or
             "slot takes" in row.reason.lower()) and
            PRICE.search(row.reason)]
    distinct = {(row.reason, row.limit_id) for row in rows}
    return rows[0] if len(distinct) == 1 else None


def proposed_test(request, balance, ad, evidence=None):
    """Returns a proposal only when the request explicitly calls for one."""
    question = request.question
    signed = _signed_test_note(evidence, question)
    direct_question = re.search(r"\bwhat\s+(?:a/b\s+)?test\s+would\b", question, re.I)
    if (not PROPOSAL.search(question) and not direct_question and signed is None) or (ad is None and signed is None):
        return None
    framing_claim = (re.search(r"\b(?:single|one)[- ]cup\b[^.!?]{0,45}\bframing\b", question, re.I)
        and evidence is not None and any(visible_as_of(arm, request.as_of).visible
        and "cup" in (arm.changed_element or "").lower()
        and "flavor" in (arm.changed_element or "").lower() for arm in evidence.comparisons))
    element = ("cup count in still" if framing_claim else
               "opening scene" if re.search(r"opening|video|clip", question, re.I) else
               "image composition" if re.search(r"\b(?:still|framing|image|photo)\b", question, re.I) else
               "copy wording")
    arms = (["current single-cup still", "same-flavor two-cup still"] if framing_claim else
            ["current " + element, "one edited " + element])
    held_fixed = (["featured flavor", "caption", "audience", "placement", "offer", "arm spend"]
                  if framing_claim else ["audience", "placement", "offer", "other creative elements"])
    row = {"status": "proposed", "comparison_id": None,
           "arms": arms,
           "varied": [element], "held_fixed": held_fixed,
           "decision_rule": ("Consider the edit only if confirmed " + request.objective +
               " improves and confirmed " + request.secondary_metric + " " +
               request.secondary_operator + " " + str(request.secondary_limit_pct) +
               "% for the edited arm."),
           "source_id": request.case_id, "base_ad_id": signed.ad_id if signed is not None else ad.ad_id}
    price_source = signed.reason if signed is not None else question
    price = PRICE.search(price_source)
    if price:
        each = Decimal(price.group(1))
        fee = FEE.search(price_source) or SETUP_ONCE.search(price_source)
        total = sum_decimal_exact((each, each, Decimal(fee.group(1)) if fee else Decimal(0)))
        row.update({"estimated_cost_usd": float(total), "available_for_test_usd": float(balance),
                    "fits_budget": total <= balance,
                    "price_source_id": signed.limit_id if signed is not None else request.case_id,
                    "price_quote": price.group(0), "per_arm_usd": float(each)})
    deadline = DATE.search(question)
    date_phrase = deadline.group(1) if deadline else None
    if date_phrase is None and re.search(r"\b(?:report|result|settle|deadline)\b", question, re.I):
        matches = list(MONTH_DATE.finditer(question))
        date_phrase = matches[-1].group() if matches else None
    if date_phrase is not None:
        days = {"delivery": 0, "reporting": 0}
        capacity_ok = True
        for match in DAY.finditer(question):
            kind = "delivery" if match.group(2).lower() == "delivery" else "reporting"
            days[kind] += int(match.group(1))
        start = request.as_of
        if signed is not None:
            note = signed.reason
            match = re.search(r"\b(?:test slot is|clearance .* begins)\s+([^.;]+)", note, re.I)
            if match:
                start = _dated(match.group(1), request.as_of) or start
            people = (re.search(r"\beach arm must book\s+(\d+)\b", note, re.I) or
                      re.search(r"\bslot takes\s+(\d+)\s+unique", note, re.I))
            daily = (re.search(r"\b(\d+)\s+assigned per arm per day\b", note, re.I) or
                     re.search(r"\broom to assign\s+(\d+)\s+per arm each day\b", note, re.I))
            capacity = re.search(r"\b(\d+)\s+available per arm\b", note, re.I)
            if people and daily and capacity:
                capacity_ok = int(people.group(1)) <= int(capacity.group(1)) and int(daily.group(1)) > 0
                if capacity_ok:
                    days["delivery"] = (int(people.group(1)) + int(daily.group(1)) - 1) // int(daily.group(1))
            review = re.search(r"\ballow\s+(\d+|one|two|three|four|five|six|seven)\s+days?\s+after delivery\b", note, re.I)
            if review:
                days["reporting"] = int(review.group(1)) if review.group(1).isdigit() else WORDS[review.group(1).lower()]
        ready = start + timedelta(days=sum(days.values()))
        due = _dated(date_phrase, request.as_of)
        row.update({"fits_deadline": bool(due and capacity_ok and days["delivery"] and days["reporting"] and ready <= due),
                    "estimated_result_date": ready.isoformat() if sum(days.values()) else None,
                    "delivery_days": days["delivery"], "review_days": days["reporting"],
                    "capacity_sufficient": capacity_ok,
                    "deadline_source_id": request.case_id})
        if signed is not None:
            row["timing_source_id"] = signed.limit_id
    return row
