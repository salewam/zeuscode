#!/usr/bin/env python3
"""Validate the immutable answer in an evidence JSON; never execute model text.

Usage: python3 zeus-real-money-validator.py /path/to/evidence.json
Only stdlib is required. Exit 0 means the answer contract passed, not that
collaboration was proven. Process evidence must be assessed separately.
"""

import json
import re
import sys
from decimal import Decimal, ROUND_HALF_UP, localcontext


# Original invoice inputs, not model output or reference_solution.
INPUTS = (
    ("A", 2, "19.90", "5", 1),
    ("B", 4, "249.00", "10", 1),
    ("C", 3, "89.90", "0", 0),
    ("D", 1, "1299.00", "20", 0),
)
FIELDS = ("charged", "refund", "net", "vat")
MONEY = re.compile(r"(?:0|[1-9][0-9]*)\.[0-9]{2}\Z", re.ASCII)
MAX_EVIDENCE_BYTES = 4 * 1024 * 1024
MAX_ANSWER_CHARS = 20000


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON object key")
        result[key] = value
    return result


def reject_constant(value):
    raise ValueError("Nonstandard JSON number: " + value)


def decode(text):
    return json.loads(
        text, object_pairs_hook=unique_object, parse_constant=reject_constant
    )


def oracle():
    """Compute each rounded cash movement before calculating net and included VAT."""
    with localcontext() as context:
        context.prec = 40
        penny = Decimal("0.01")
        hundred = Decimal("100")
        rate = Decimal("20")
        totals = dict.fromkeys(FIELDS, Decimal("0.00"))
        rows = []
        for item_id, quantity, price, discount, returned in INPUTS:
            discounted_unit = Decimal(price) * (
                Decimal("1") - Decimal(discount) / hundred
            )
            charged = (Decimal(quantity) * discounted_unit).quantize(
                penny, rounding=ROUND_HALF_UP
            )
            refund = (Decimal(returned) * discounted_unit).quantize(
                penny, rounding=ROUND_HALF_UP
            )
            net = charged - refund
            vat = (net * rate / (hundred + rate)).quantize(
                penny, rounding=ROUND_HALF_UP
            )
            values = dict(zip(FIELDS, (charged, refund, net, vat)))
            row = {"id": item_id}
            for field in FIELDS:
                row[field] = format(values[field], ".2f")
                totals[field] += values[field]
            rows.append(row)
        return {
            "lines": rows,
            "totals": {key: format(totals[key], ".2f") for key in FIELDS},
        }


def main(argv):
    checks = []
    failures = []

    def record(name, passed, message):
        passed = bool(passed)
        checks.append({"name": name, "passed": passed})
        if not passed:
            failures.append({"check": name, "message": message})
        return passed

    def finish():
        passed = bool(checks) and not failures
        print(json.dumps(
            {"passed": passed, "checks": checks, "failures": failures},
            ensure_ascii=False,
            separators=(",", ":"),
        ))
        return 0 if passed else 1

    if not record("argument", len(argv) == 2, "Expected one evidence JSON path"):
        return finish()

    try:
        with open(argv[1], "rb") as handle:
            raw = handle.read(MAX_EVIDENCE_BYTES + 1)
        if len(raw) > MAX_EVIDENCE_BYTES:
            raise ValueError("Evidence exceeds 4 MiB")
        evidence = decode(raw.decode("utf-8"))
    except (OSError, UnicodeError, ValueError, RecursionError) as error:
        record("evidence_json", False, type(error).__name__ + ": " + str(error))
        return finish()

    if not record("evidence_object", isinstance(evidence, dict), "Evidence must be an object"):
        return finish()
    required = {"goal", "status_code", "metadata", "answer", "process_evidence", "source"}
    record("evidence_fields", required.issubset(evidence), "Missing required evidence fields")
    goal = evidence.get("goal")
    record("evidence_goal", isinstance(goal, str) and bool(goal.strip()), "Missing original goal")
    status = evidence.get("status_code")
    record(
        "request_success", type(status) is int and 200 <= status < 300,
        "Real request did not have an integer successful HTTP status",
    )
    answer = evidence.get("answer")
    if not record(
        "answer_text", isinstance(answer, str) and 0 < len(answer) <= MAX_ANSWER_CHARS,
        "Answer must be unchanged text of at most 20000 characters",
    ):
        return finish()

    try:
        actual = decode(answer)
    except (ValueError, RecursionError) as error:
        record("answer_json", False, type(error).__name__ + ": " + str(error))
        return finish()
    record("answer_json", True, "")
    if not record("answer_object", isinstance(actual, dict), "Answer must be an object"):
        return finish()
    record("answer_keys", set(actual) == {"lines", "totals"}, "Unexpected or missing root keys")
    expected = oracle()
    rows = actual.get("lines")
    if record("lines_shape", isinstance(rows, list) and len(rows) == len(INPUTS), "Exactly four lines required"):
        for index, expected_row in enumerate(expected["lines"]):
            row = rows[index]
            prefix = "line_" + expected_row["id"]
            if not record(prefix + "_object", isinstance(row, dict), "Line must be an object"):
                continue
            record(prefix + "_keys", set(row) == {"id", *FIELDS}, "Unexpected or missing line keys")
            record(prefix + "_id", row.get("id") == expected_row["id"], "Line ids must be A,B,C,D in order")
            for field in FIELDS:
                value = row.get(field)
                valid = isinstance(value, str) and MONEY.fullmatch(value) is not None
                record(prefix + "_" + field + "_format", valid, "Money must be a nonnegative decimal string with two places")
                record(
                    prefix + "_" + field + "_value", valid and value == expected_row[field],
                    "Expected " + expected_row[field] + " from original inputs and prescribed rounding",
                )

    totals = actual.get("totals")
    if record("totals_object", isinstance(totals, dict), "Totals must be an object"):
        record("totals_keys", set(totals) == set(FIELDS), "Unexpected or missing total keys")
        for field in FIELDS:
            value = totals.get(field)
            valid = isinstance(value, str) and MONEY.fullmatch(value) is not None
            record("total_" + field + "_format", valid, "Money must be a nonnegative decimal string with two places")
            record(
                "total_" + field + "_value", valid and value == expected["totals"][field],
                "Expected " + expected["totals"][field] + " as the sum of independently calculated line amounts",
            )
    return finish()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
