#!/usr/bin/env python3
"""Read actual Result/Turn JSON evidence; never invoke models or execute answers.

Usage: python3 zeus-real-synergy-validator.py actual-run.json
Exit 0: mechanical checks passed, NOT a semantic synergy verdict.
Exit 1: objective failure; 2: invalid input; 3: required evidence missing.
Supported envelopes and evidence limitations: zeus-real-synergy.json.
"""

import json
import sys
from pathlib import Path


GOAL = (
    "На складе A=7, B=5, C=3. Обработай заказы строго по очереди: "
    "1 — A:5, B:1; 2 — A:3, C:2; 3 — B:4, C:1; 4 — A:2, C:2. "
    "Заказ принимается только целиком; при нехватке откажи без изменения "
    "остатков и продолжай. Верни только JSON с accepted (номера принятых "
    "заказов по порядку), rejected (объекты с id и shortage — только "
    "недостающие товары и количества на момент отказа), remaining "
    "(остатки A, B, C)."
)


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON object key")
        result[key] = value
    return result


def reject_constant(value):
    raise ValueError("Non-finite JSON number")


def load_json(text):
    return json.loads(text, object_pairs_hook=unique_object,
                      parse_constant=reject_constant)


def exact(left, right):
    # JSON equality with number and boolean types preserved, unlike Python ==.
    return json.dumps(left, sort_keys=True, ensure_ascii=False, allow_nan=False) == (
        json.dumps(right, sort_keys=True, ensure_ascii=False, allow_nan=False)
    )


def stock_oracle():
    remaining = {"A": 7, "B": 5, "C": 3}
    orders = [(1, {"A": 5, "B": 1}), (2, {"A": 3, "C": 2}),
              (3, {"B": 4, "C": 1}), (4, {"A": 2, "C": 2})]
    accepted, rejected = [], []
    for order_id, quantities in orders:
        shortage = {item: count - remaining[item]
                    for item, count in quantities.items()
                    if count > remaining[item]}
        if shortage:
            rejected.append({"id": order_id, "shortage": shortage})
            continue
        for item, count in quantities.items():
            remaining[item] -= count
        accepted.append(order_id)
    return {"accepted": accepted, "rejected": rejected,
            "remaining": remaining}


def locate_trace(data):
    trace = data.get("recovery_trace")
    if isinstance(trace, dict):
        result = trace.get("result")
        if isinstance(result, dict):
            return result, trace.get("turns", data.get("turns")), "$.recovery_trace.result"
        if isinstance(trace.get("events"), list):
            return trace, trace.get("turns", data.get("turns")), "$.recovery_trace"
    if isinstance(data.get("result"), dict):
        return data["result"], data.get("turns"), "$.result"
    if isinstance(data.get("events"), list):
        return data, data.get("turns"), "$"
    return None, None, None


def response_text(data):
    response = data.get("response")
    if isinstance(response, str):
        return response
    if isinstance(response, dict):
        choices = response.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            message = choices[0].get("message")
            if isinstance(message, dict) and isinstance(message.get("content"), str):
                return message["content"]
    return None


def check_sequence(events):
    sequence = [(event["actor"], event["phase"]) for event in events]
    ordinary = [("local", "plan"), ("peer", "answer"),
                ("local", "review"), ("peer", "final")]
    if sequence == ordinary:
        return all(event["status"] == "answer" for event in events)
    if len(events) not in (6, 7):
        return False
    if sequence[:3] != [("local", "plan"), ("peer", "answer"),
                        ("local", "clarify")]:
        return False
    if sequence[-2:] != ordinary[-2:]:
        return False
    if any(pair != ("peer", "step") for pair in sequence[3:-2]):
        return False
    if events[1]["status"] != "refused" or events[1].get("reason") != "ambiguous":
        return False
    if any(event["status"] != "answer" for index, event in enumerate(events) if index != 1):
        return False
    steps = [event.get("subtask", "") for event in events[3:-2]]
    return all(step.strip() for step in steps) and len({step.strip() for step in steps}) == len(steps)


def validate(data):
    checks = []

    def add(name, status, detail, **extra):
        checks.append({"check": name, "status": status, "detail": detail, **extra})

    goal = data.get("goal")
    goal_known = isinstance(goal, str) and bool(goal.strip())
    add("original_goal", "observed" if goal_known else "needs_review",
        "Исходная цель присутствует." if goal_known else "Нет исходной цели вне результатов компонентов.")
    capture_kind = data.get("capture_kind", "unspecified")
    result, turns, result_path = locate_trace(data)
    text = response_text(data)
    response_present = "response" in data
    if response_present and text is None:
        add("response_shape", "failed", "Неподдерживаемая форма response: нужен текст либо choices[0].message.content.")
    if "status_code" in data:
        code = data["status_code"]
        ok = type(code) is int and 200 <= code < 300
        add("http_success", "observed" if ok else "failed", "Проверен переданный HTTP-статус.")

    events = []
    valid_events = False
    if result is None:
        add("native_result", "needs_review", "Настоящий Result отсутствует; имена, метаданные и число вызовов его не заменяют.")
    else:
        events = result.get("events")
        valid_events = isinstance(events, list) and bool(events)
        if valid_events:
            for event in events:
                if not isinstance(event, dict):
                    valid_events = False
                    break
                if any(not isinstance(event.get(key), str) for key in ("actor", "phase", "status", "text")):
                    valid_events = False
                    break
                if not event["text"].strip() or any(not isinstance(event.get(key, ""), str) for key in ("subtask", "reason")):
                    valid_events = False
                    break
        shape = isinstance(result.get("status"), str) and isinstance(result.get("answer"), str)
        add("native_result", "observed" if shape and isinstance(events, list) else "failed",
            "Проверены поля Result, не происхождение данных.", pointer=result_path)
        success = result.get("status") == "answer"
        add("successful_run", "observed" if success else "failed",
            "Ответ получен." if success else "Прогон не завершился статусом answer; это не успешная синергия.")
        add("event_records", "observed" if valid_events else "failed",
            "Проверены непустые события и типы полей; смысл текста отдельно не доказан.")
        if valid_events:
            add("phase_sequence", "observed" if check_sequence(events) else "failed",
                "Проверен порядок plan/answer/review/final либо допустимая ветка clarify/step.",
                sequence=[{"index": i, "actor": event["actor"], "phase": event["phase"],
                           "status": event["status"]} for i, event in enumerate(events)])
            last = events[-1]
            final_ok = (success and last["actor"] == "peer" and last["phase"] == "final"
                        and last["status"] == "answer" and result.get("answer") == last["text"])
            add("final_text_preserved", "observed" if final_ok else "failed",
                "Успешный Result.answer должен точно совпадать с последним peer/final.")
            if isinstance(result.get("calls"), int):
                calls = result["calls"]
                calls_ok = type(calls) is int and len(events) <= calls <= 8
                if success:
                    calls_ok = calls_ok and calls == len(events)
                add("call_count_consistency", "observed" if calls_ok else "failed",
                    "Число вызовов проверено только на согласованность, не на смысловой вклад.")
        if isinstance(result.get("answer"), str):
            if response_present and text is not None:
                add("external_text_preserved", "observed" if text == result["answer"] else "failed",
                    "Сравнение внешнего текста с Result.answer без изменения строк.")
            if text is None:
                text = result["answer"]

    if not isinstance(turns, list) or not turns:
        add("turn_history_transmission", "needs_review",
            "Нет захваченных перед вызовом Turns. Result.events не доказывает фактическую передачу истории.")
        add("unchanged_goal", "needs_review", "Нет фактических запросов каждого этапа для сравнения цели.")
    elif not valid_events:
        add("turn_history_transmission", "needs_review", "Нет корректных Result.events для сопоставления с Turns.")
        add("unchanged_goal", "needs_review", "Проверка полного прогона невозможна без корректного Result.")
    else:
        history_errors, goal_errors, missing_goal = [], [], not goal_known
        first_request = turns[0].get("request") if isinstance(turns[0], dict) else None
        if len(turns) != len(events):
            # Successful runs require one returned event per call. A failed last
            # call may have no Event; successful_run already reports that failure.
            if result.get("status") == "answer" or len(turns) != len(events) + 1:
                history_errors.append({"index": None, "issue": "turn_event_count"})
        for index, turn in enumerate(turns):
            if not isinstance(turn, dict):
                history_errors.append({"index": index, "issue": "turn_not_object"})
                goal_errors.append({"index": index, "issue": "turn_not_object"})
                continue
            request = turn.get("request")
            if not isinstance(request, dict) or not isinstance(request.get("goal"), str):
                goal_errors.append({"index": index, "issue": "request_missing"})
            else:
                if goal_known and request["goal"] != goal:
                    goal_errors.append({"index": index, "issue": "original_goal_changed"})
                if not exact(request, first_request):
                    goal_errors.append({"index": index, "issue": "request_changed"})
            history = turn.get("history")
            if not isinstance(history, list) or index > len(events) or not exact(history, events[:index]):
                history_errors.append({"index": index, "issue": "history_not_exact_prior_prefix"})
            if index < len(events):
                event = events[index]
                if any(turn.get(key, "") != event.get(key, "") for key in ("actor", "phase", "subtask")):
                    history_errors.append({"index": index, "issue": "turn_event_mismatch"})
        add("turn_history_transmission", "failed" if history_errors else "observed",
            "Сопоставлены фактические Turns и предшествующие события; достоверность захвата подтверждает исполнитель.",
            errors=history_errors)
        add("unchanged_goal", "failed" if goal_errors else ("needs_review" if missing_goal else "observed"),
            "Проверяется точное сохранение исходной цели и полного request, а не смысловое выполнение.",
            errors=goal_errors)

    if valid_events:
        reviews = [(i, event) for i, event in enumerate(events)
                   if event["actor"] == "local" and event["phase"] == "review"]
        finals = [(i, event) for i, event in enumerate(events)
                  if event["actor"] == "peer" and event["phase"] == "final"]
        if reviews and finals:
            review_index, review = reviews[-1]
            final_index, final = finals[-1]
            drafts = [(i, event) for i, event in enumerate(events[:review_index])
                      if event["actor"] == "peer" and event["status"] == "answer"]
            draft_index, draft = drafts[-1] if drafts else (None, None)
            add("criticism_response", "needs_review",
                "Различие текста не доказывает исправления, совпадение не доказывает независимого подтверждения. Нужен содержательный разбор.",
                review_index=review_index, final_index=final_index,
                comparison_base_index=draft_index,
                comparison_base_phase=draft["phase"] if draft else None,
                final_differs_from_prior_peer_text=(final["text"] != draft["text"]) if draft else None,
                review_exactly_repeats_prior_peer_text=(review["text"] == draft["text"]) if draft else None)
        else:
            add("criticism_response", "needs_review", "Нет пары local/review и peer/final для оценки замечаний.")
    else:
        add("criticism_response", "needs_review", "Недостаточно реальных событий для оценки замечаний.")

    if goal == GOAL:
        if text is None:
            add("independent_stock_oracle", "needs_review", "Нет текста ответа для независимой проверки.")
        else:
            expected = stock_oracle()
            try:
                actual = load_json(text)
                ok = exact(actual, expected)
            except (ValueError, TypeError, RecursionError):
                ok = False
            add("independent_stock_oracle", "observed" if ok else "failed",
                "Проверено полное совпадение с независимым последовательным списанием, включая типы значений.",
                expected=expected)
    else:
        add("independent_stock_oracle", "not_applicable",
            "Исходная цель отличается от складского сценария. Для иной задачи нужен её отдельный проверяющий инструмент.")

    add("semantic_complementarity", "needs_review",
        "Нужно указать конкретный вклад минимум двух компонентов и его отражение в финале. Число этапов и правильный финал сами по себе недостаточны.")
    failures = [item["check"] for item in checks if item["status"] == "failed"]
    required = {"original_goal", "native_result", "successful_run", "event_records",
                "phase_sequence", "final_text_preserved", "turn_history_transmission", "unchanged_goal"}
    if goal == GOAL:
        required.add("independent_stock_oracle")
    observed = {item["check"] for item in checks if item["status"] == "observed"}
    missing = sorted(required - observed - set(failures))
    exit_code = 1 if failures else (3 if missing else 0)
    return {
        "schema": "zeus-synergy-evidence/v1",
        "capture_kind": capture_kind,
        "evidence_scope": "Supplied trace only; direct runtime evidence is not production gateway evidence.",
        "objective_status": "failed" if failures else ("incomplete" if missing else "passed"),
        "synergy_verdict": "needs_review",
        "final_author_on_success": "peer",
        "independent_three_model_claim": "not_established",
        "failures": failures,
        "missing_required_evidence": missing,
        "checks": checks,
        "exit_code": exit_code,
        "warning": "Exit 0 proves only listed mechanical checks. It is not approval of semantic synergy or capture authenticity."
    }


def main():
    if len(sys.argv) != 2:
        print(json.dumps({"error": "Usage: python3 zeus-real-synergy-validator.py actual-run.json", "exit_code": 2}))
        return 2
    try:
        data = load_json(Path(sys.argv[1]).read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Evidence root must be a JSON object")
        report = validate(data)
    except (OSError, UnicodeError, ValueError, TypeError, RecursionError) as error:
        # Do not echo file contents, provider replies or arbitrary exception text.
        print(json.dumps({"error": "Cannot validate input JSON", "error_type": type(error).__name__, "exit_code": 2}))
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
    return report["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
