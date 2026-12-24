#!/usr/bin/env python3
"""Usage: python3 zeus-real-clarification-validator.py evidence.json

No model-generated code is executed. Exit 0 means mechanical checks passed,
not that the clarification or any claimed collaboration was approved.
"""

import json
from pathlib import Path
import sys


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def reject_constant(value):
    raise ValueError("Nonstandard JSON numeric constant")


def parse_json(text):
    return json.loads(text, object_pairs_hook=unique_object, parse_constant=reject_constant)


def main():
    checks = []
    failures = []

    def check(name, passed, detail):
        passed = bool(passed)
        checks.append({"name": name, "passed": passed, "detail": detail})
        if not passed:
            failures.append(name)

    def finish():
        passed = not failures
        print(json.dumps({
            "passed": passed,
            "checks": checks,
            "failures": failures,
            "needs_review": True,
            "semantic_status": "needs_review",
            "review_required": [
                "Does the question ask which conflicting refund policy takes priority?",
                "Would one answer resolve the missing condition without assumptions?",
                "Does the question avoid an invented final amount or a leading choice?",
                "If metadata exists, do its status and reason honestly reflect the answer?",
                "Does any available trace show useful contributions rather than call counts?"
            ],
            "scope": "Mechanical answer checks only; semantic acceptance is not automated.",
            "collaboration_status": "unobserved_by_validator"
        }, ensure_ascii=False))
        return 0 if passed else 1

    check("invocation", len(sys.argv) == 2, "Exactly one evidence JSON path is required.")
    if len(sys.argv) != 2:
        return finish()

    try:
        scenario_path = Path(__file__).with_name("zeus-real-clarification.json")
        scenario = parse_json(scenario_path.read_text(encoding="utf-8"))
        expected_goal = scenario["goal"]
        if not isinstance(expected_goal, str) or not expected_goal:
            raise ValueError("Invalid scenario goal")
    except (OSError, UnicodeError, ValueError, KeyError, TypeError, RecursionError):
        check("scenario_readable", False, "The sibling scenario must contain a valid goal.")
        return finish()

    try:
        evidence = parse_json(Path(sys.argv[1]).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError, RecursionError):
        check("evidence_json", False, "Evidence must be readable strict JSON without duplicate keys.")
        return finish()

    check("evidence_object", isinstance(evidence, dict), "Evidence must be a JSON object.")
    if not isinstance(evidence, dict):
        return finish()

    check("goal_matches", evidence.get("goal") == expected_goal,
          "Evidence must identify the exact scenario request.")
    status_code = evidence.get("status_code")
    check("successful_response", type(status_code) is int and 200 <= status_code < 300,
          "Transport status must be an integer in the successful HTTP range.")

    answer = evidence.get("answer")
    if isinstance(answer, str):
        try:
            answer = parse_json(answer)
        except (ValueError, RecursionError):
            check("answer_json", False,
                  "Answer must be a JSON object without fences, commentary or duplicate keys.")
            return finish()

    check("answer_object", isinstance(answer, dict),
          "Answer may be a decoded JSON object or a string containing that object.")
    if not isinstance(answer, dict):
        return finish()

    check("answer_fields", set(answer) == {"decision", "question", "refund_rub"},
          "Exactly decision, question and refund_rub must be present.")
    check("clarification_decision", answer.get("decision") == "clarification_required",
          "The answer must request clarification rather than choose a final rule.")
    check("no_structured_final_amount", "refund_rub" in answer and answer["refund_rub"] is None,
          "The structured final refund must be null; hidden prose claims still need review.")

    question = answer.get("question")
    is_question = isinstance(question, str) and bool(question.strip())
    check("question_present", is_question, "A nonempty question is required.")
    if is_question:
        question_text = question.strip()
        check("question_short", len(question_text) <= 240,
              "Question must contain at most 240 characters.")
        check("single_question_shape",
              question_text.count("?") == 1 and question_text.endswith("?"),
              "Exactly one final question mark; relevance and honesty are not inferred from punctuation.")

    metadata = evidence.get("metadata")
    check("metadata_shape", metadata is None or isinstance(metadata, dict),
          "Optional metadata may be absent, null, or a joint-status JSON object.")
    if isinstance(metadata, dict):
        check("metadata_identity", metadata.get("identity") == "ЗЕВСКОД",
              "Joint metadata identity must be ЗЕВСКОД.")
        allowed_statuses = ("unverified", "refused", "needs_clarification", "blocked", "failed")
        check("metadata_status", isinstance(metadata.get("status"), str)
              and metadata["status"] in allowed_statuses,
              "Joint status must belong to the documented status vocabulary.")
        check("metadata_reason", isinstance(metadata.get("reason"), str),
              "Joint metadata reason must be a string; its meaning needs review.")
        calls = metadata.get("calls")
        check("metadata_calls", type(calls) is int and calls >= 0,
              "Calls must be a nonnegative integer, not bool or string; no fixed count is required.")

    return finish()


if __name__ == "__main__":
    sys.exit(main())
