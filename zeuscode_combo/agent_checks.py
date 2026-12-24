"""Exact answers for two deliberately narrow, bounded task formats."""

import ast
import json
import re

_MAX_TEXT = 4096
_MAX_DIGITS = 100
_MAX_ITEMS = 256
_MAX_NODES = 512
_NUMBER = r"-?(?:0|[1-9][0-9]*)"
_ARITHMETIC = re.compile(r"Вычисли: ([0-9+*/() \t-]+)\. Только число\.")
_SELECTION = re.compile(
    rf"Из \[({_NUMBER}(?:, {_NUMBER})*|)\] выбери чётные строго больше ({_NUMBER}), "
    r"в исходном порядке\. Только JSON с ключами items и sum\."
)
_INTEGER = re.compile(rf"{_NUMBER}")


def _bounded(value: int) -> int:
    if abs(value) >= 10 ** _MAX_DIGITS:
        raise ValueError("integer too large")
    return value


def _arithmetic(expression: str) -> int:
    tree = ast.parse(expression, mode="eval")
    if sum(1 for _ in ast.walk(tree)) > _MAX_NODES:
        raise ValueError("expression too complex")

    def calculate(node: ast.AST, depth: int = 0) -> int:
        if depth > 64:
            raise ValueError("expression too deep")
        if isinstance(node, ast.Constant) and type(node.value) is int:
            return _bounded(node.value)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            value = calculate(node.operand, depth + 1)
            return _bounded(value if isinstance(node.op, ast.UAdd) else -value)
        if not isinstance(node, ast.BinOp):
            raise ValueError("unsupported expression")
        left = calculate(node.left, depth + 1)
        right = calculate(node.right, depth + 1)
        if isinstance(node.op, ast.Add):
            return _bounded(left + right)
        if isinstance(node.op, ast.Sub):
            return _bounded(left - right)
        if isinstance(node.op, ast.Mult):
            return _bounded(left * right)
        if isinstance(node.op, ast.Div) and right and left % right == 0:
            return _bounded(left // right)
        raise ValueError("unsupported or inexact operation")

    return calculate(tree.body)


def _parity(goal: str) -> str | None:
    text = ' '.join(goal.casefold().replace('ё', 'е').split())
    command = r'(оставь|верни|выбери|удали|исключи) (?:только )?((?:не)?четные)(?: числа)?'
    items = r'\[([+0-9, -]*)\]'
    tail = (r'(?: в исходном порядке| по порядку)?(?:, сохрани порядок|, сохрани повторы| с повторами| без удаления повторов)?'
            r'(?:\. только json)?\.?')
    match = re.fullmatch(rf'из списка {items} {command}{tail}', text)
    if match:
        raw, verb, parity = match.groups()
    else:
        match = re.fullmatch(rf'{command} из (?:списка )?{items}{tail}', text)
        if not match:
            return None
        verb, parity, raw = match.groups()
    parts = [part.strip() for part in raw.split(',')] if raw.strip() else []
    if len(parts) > _MAX_ITEMS or any(not re.fullmatch(r'[+-]?(?:0|[1-9][0-9]{0,99})', p) for p in parts):
        return None
    odd = parity.startswith('не') ^ (verb in ('удали', 'исключи'))
    return json.dumps([v for v in map(int, parts) if v % 2 == odd], separators=(',', ':'))


def expected(goal: str) -> str | None:
    if not isinstance(goal, str) or len(goal) > _MAX_TEXT:
        return None
    match = _ARITHMETIC.fullmatch(goal)
    if match:
        try:
            return str(_arithmetic(match.group(1)))
        except (ValueError, SyntaxError, RecursionError, MemoryError):
            return None
    if '[' in goal:
        parity = _parity(goal)
        if parity is not None:
            return parity
    elif 'руб' in goal.casefold():
        from .quantity import price_answer
        return price_answer(goal)
    match = _SELECTION.fullmatch(goal)
    if not match:
        return None
    raw_items, raw_threshold = match.groups()
    parts = raw_items.split(", ") if raw_items else []
    if len(parts) > _MAX_ITEMS or any(len(part.lstrip("-")) > _MAX_DIGITS for part in parts + [raw_threshold]):
        return None
    items = [int(part) for part in parts if int(part) % 2 == 0 and int(part) > int(raw_threshold)]
    total = sum(items)
    try:
        _bounded(total)
    except ValueError:
        return None
    return json.dumps({"items": items, "sum": total}, ensure_ascii=False, separators=(",", ":"))


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _parse_answer(text: str) -> object:
    if len(text) > _MAX_TEXT:
        raise ValueError("answer too long")
    return json.loads(text, object_pairs_hook=_unique_object, parse_constant=lambda _: (_ for _ in ()).throw(ValueError("invalid constant")))


def matches(answer: str, expected: str) -> bool:
    if not isinstance(answer, str) or not isinstance(expected, str):
        return False
    try:
        if _INTEGER.fullmatch(expected):
            return bool(_INTEGER.fullmatch(answer)) and len(answer) <= _MAX_DIGITS + 1 and int(answer) == int(expected)
        actual = _parse_answer(answer)
        wanted = _parse_answer(expected)
        if isinstance(wanted, list):
            return (
                isinstance(actual, list)
                and len(actual) <= _MAX_ITEMS
                and len(wanted) <= _MAX_ITEMS
                and all(type(item) is int for value in (actual, wanted) for item in value)
                and actual == wanted
            )
        for value in (actual, wanted):
            if not isinstance(value, dict) or set(value) != {"items", "sum"}:
                return False
            if not isinstance(value["items"], list) or len(value["items"]) > _MAX_ITEMS:
                return False
            if type(value["sum"]) is not int or any(type(item) is not int for item in value["items"]):
                return False
        return actual == wanted
    except (ValueError, TypeError, RecursionError, MemoryError):
        return False


def literal_checks(goal):
    """Only deterministic rules create independent checks, never model claims."""
    from .team_recovery import Check
    truth = expected(goal)
    return () if truth is None else (Check(
        id="literal-goal", kind="numbers", payload={"oracle": "literal_goal"},
        expected=truth, origin="independent",
    ),)


def _same_json(left, right):
    if type(left) is not type(right):
        return False
    if isinstance(left, list):
        return len(left) == len(right) and all(_same_json(a, b) for a, b in zip(left, right))
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(_same_json(left[key], right[key]) for key in left)
    return left == right


def _snapshot_patch(request, candidate):
    import hashlib
    from .check_runtime import loads
    context = loads(request.context)
    patch = loads(candidate.text)
    if not isinstance(context, dict) or not isinstance(context.get("files"), list):
        raise ValueError("snapshot_required")
    if not isinstance(patch, dict) or set(patch) != {"path", "before_hash", "old", "new"}:
        raise ValueError("invalid_patch_fields")
    if not all(isinstance(value, str) for value in patch.values()) or not patch["old"] or patch["old"] == patch["new"]:
        raise ValueError("invalid_patch")
    files = [item for item in context["files"] if isinstance(item, dict) and item.get("path") == patch["path"]]
    if len(files) != 1 or not isinstance(files[0].get("content"), str):
        raise ValueError("ambiguous_snapshot")
    source = files[0]["content"]
    before = hashlib.sha256(source.encode("utf-8")).hexdigest()
    if before != files[0].get("sha256") or before != patch["before_hash"]:
        raise ValueError("snapshot_hash_mismatch")
    if source.count(patch["old"]) != 1:
        raise ValueError("ambiguous_patch")
    return context, patch, source.replace(patch["old"], patch["new"], 1)


def _python_source(request, candidate):
    text = candidate.text.strip()
    if text.startswith("{"):
        from .check_runtime import loads
        artifact = loads(candidate.text)
        if isinstance(artifact, dict) and set(artifact) == {"code"} and isinstance(artifact["code"], str):
            return artifact["code"]
        return _snapshot_patch(request, candidate)[2]
    from .team_recovery import _python_text
    return _python_text(candidate.text)


def _sql_payload(payload, sql):
    from .check_runtime import loads
    if not isinstance(payload, dict) or set(payload) != {"tables", "expected_rows"}:
        raise ValueError("invalid_sql_payload")
    tables = payload["tables"]
    if not isinstance(tables, list) or not 1 <= len(tables) <= 16:
        raise ValueError("invalid_sql_tables")
    names = set()
    for table in tables:
        if not isinstance(table, dict) or set(table) != {"name", "columns", "rows"}:
            raise ValueError("invalid_sql_table")
        name = table["name"]
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,62}", name) or name.casefold() in names:
            raise ValueError("invalid_sql_identifier")
        names.add(name.casefold())
        columns = table["columns"]
        if not isinstance(columns, list) or not 1 <= len(columns) <= 64:
            raise ValueError("invalid_sql_columns")
        column_names = set()
        for column in columns:
            if not isinstance(column, list) or len(column) != 2:
                raise ValueError("invalid_sql_column")
            key, kind = column
            if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,62}", key) or key.casefold() in column_names or kind not in {"INTEGER", "REAL", "TEXT", "NUMERIC", "BLOB"}:
                raise ValueError("invalid_sql_column")
            column_names.add(key.casefold())
        rows = table["rows"]
        if not isinstance(rows, list) or len(rows) > 1000:
            raise ValueError("sql_row_limit")
        for row in rows:
            if not isinstance(row, list) or len(row) != len(columns) or any(type(value) not in (str, int, float, bool, type(None)) for value in row):
                raise ValueError("invalid_sql_row")
    if not isinstance(payload["expected_rows"], list) or len(payload["expected_rows"]) > 1000:
        raise ValueError("invalid_expected_rows")
    # Enforce finite JSON before any subprocess. SQLite supplies the SQL parser.
    loads(json.dumps(payload, allow_nan=False))
    if not isinstance(sql, str) or not re.match(r"\s*(?:SELECT|WITH)\b", sql, re.IGNORECASE):
        raise ValueError("select_required")
    return {"tables": tables, "sql": sql}


def _file_receipt(request, candidate, payload):
    import hashlib
    if not isinstance(payload, dict) or set(payload) != {"receipt"}:
        raise ValueError("invalid_file_payload")
    receipt = payload["receipt"]
    context, patch, source = _snapshot_patch(request, candidate)
    if not isinstance(receipt, dict) or receipt.get("status") != "applied":
        raise ValueError("completed_write_required")
    root = context.get("root")
    if not isinstance(root, str) or not root or receipt.get("root") != root or receipt.get("path") != patch["path"]:
        raise ValueError("receipt_scope_mismatch")
    if receipt.get("version") != 1 or receipt.get("task_id") != request.task_id or not receipt.get("nonce") or receipt.get("error"):
        raise ValueError("invalid_write_receipt")
    proposal = hashlib.sha256(json.dumps({"root": root, "patch": patch}, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()
    after = hashlib.sha256(source.encode("utf-8")).hexdigest()
    if receipt.get("before_hash") != patch["before_hash"] or receipt.get("after_hash") != after or receipt.get("proposal_hash") != proposal:
        raise ValueError("receipt_hash_mismatch")
    return "Applied write receipt matches snapshot and patch; file integrity only, not behavioral correctness."


async def check_candidate(request, candidate, checks):
    """One receipt per check, tied to this exact candidate, without host exec."""
    import asyncio
    import time
    from copy import deepcopy
    from . import check_runtime
    from .team_recovery import Evidence

    receipts = []
    for definition in checks:
        check = deepcopy(definition)
        check_sha256 = check.fingerprint
        trusted = check in request.checks and check.origin in {"user", "independent"}
        origin = check.origin if trusted else "model"
        def receipt(status, output="", reason=""):
            if len(output) > 24000:
                output = output[:23960] + "\n[output truncated]"
            return Evidence(check_id=check.id, artifact_sha256=candidate.sha256,
                            status={"pass": "passed", "fail": "failed"}.get(status, status), output=output, reason=reason,
                            origin=origin, check_sha256=check_sha256)
        try:
            if request.deadline is not None and time.monotonic() >= request.deadline:
                receipts.append(receipt("error", reason="deadline"))
                continue
            if check.origin != "model" and not trusted:
                receipts.append(receipt("blocked", reason="untrusted_check_origin"))
                continue
            if check.kind == "references":
                if (not trusted or check.payload != {"source": "request_context"}
                        or check.expected is not None):
                    receipts.append(receipt("blocked", reason="invalid_reference_check"))
                    continue
                from . import project_analysis
                context = check_runtime.loads(request.context)
                if (not isinstance(context, dict) or set(context) != {"evidence", "scope"}
                        or not isinstance(context["scope"], dict)):
                    raise ValueError("invalid_reference_context")
                try:
                    findings = project_analysis.validate_findings(
                        check_runtime.loads(candidate.text), context["evidence"],
                    )
                except (ValueError, TypeError, KeyError):
                    receipts.append(receipt("fail", reason="project_reference_mismatch"))
                else:
                    receipts.append(receipt(
                        "pass", json.dumps({"references": len(findings)}), "references_match",
                    ))
                continue
            if check.kind == "file":
                if not trusted:
                    receipts.append(receipt("blocked", reason="model_file_check_forbidden"))
                else:
                    receipts.append(receipt("pass", _file_receipt(request, candidate, check.payload)))
                continue
            if check.kind == "numbers" and isinstance(check.payload, dict) and "oracle" in check.payload:
                if not trusted or check.origin != "independent" or check.payload != {"oracle": "literal_goal"}:
                    receipts.append(receipt("blocked", reason="invalid_literal_oracle"))
                    continue
                truth = expected(request.goal)
                if truth is None or truth != check.expected:
                    receipts.append(receipt("blocked", reason="literal_oracle_mismatch"))
                else:
                    receipts.append(receipt("pass" if matches(candidate.text, truth) else "fail", truth, "literal_goal"))
                continue
            if check.kind == "python":
                if not isinstance(check.payload, dict) or set(check.payload) != {"tests"} or not isinstance(check.payload["tests"], str) or not check.payload["tests"].strip():
                    raise ValueError("python_tests_required")
                source = _python_source(request, candidate)
                ast.parse(source)
                test_tree = ast.parse(check.payload["tests"])
                if not any(isinstance(node, ast.Assert) for node in ast.walk(test_tree)):
                    raise ValueError("python_assertions_required")
                payload = {"source": source, "tests": check.payload["tests"]}
            elif check.kind == "numbers":
                if not isinstance(check.payload, dict) or set(check.payload) != {"code", "inputs"} or not isinstance(check.payload["code"], str):
                    raise ValueError("invalid_numbers_payload")
                tree = ast.parse(check.payload["code"])
                functions = [node for node in tree.body if isinstance(node, ast.FunctionDef)]
                calculations = [node for node in functions if node.name == "calculate"]
                if len(calculations) != 1 or any(not isinstance(node, (ast.Import, ast.ImportFrom, ast.FunctionDef)) for node in tree.body):
                    raise ValueError("calculate_function_required")
                function = calculations[0]
                args = function.args
                if any(node.decorator_list for node in functions) or args.posonlyargs or len(args.args) != 1 or args.args[0].arg != "inputs" or args.vararg or args.kwarg or args.kwonlyargs or args.defaults:
                    raise ValueError("calculate_inputs_required")
                check_runtime.loads(candidate.text)
                payload = check.payload
            elif check.kind == "sql":
                payload = _sql_payload(check.payload, candidate.text)
            else:
                receipts.append(receipt("blocked", reason="unsupported_check_kind"))
                continue
            result = await check_runtime.execute(check.kind, payload, deadline=request.deadline)
            if result.status != "completed":
                receipts.append(receipt(result.status if result.status in {"fail", "error", "blocked", "cancelled"} else "error", result.output, result.reason))
                continue
            if check.kind == "numbers":
                passed = _same_json(check_runtime.loads(candidate.text), result.value)
                output = json.dumps(result.value, ensure_ascii=False, allow_nan=False)
            elif check.kind == "sql":
                passed = isinstance(result.value, dict) and _same_json(result.value.get("rows"), check.payload["expected_rows"])
                output = json.dumps(result.value, ensure_ascii=False, allow_nan=False)
            else:
                passed, output = True, result.output
            if check.kind == "python":
                output = "Python and assertions share a process; this pass is an observation, not independent proof.\n" + output
            reason = {"python": "python_execution_observation", "sql": "sqlite_rows_only", "numbers": "executed_oracle_comparison"}[check.kind]
            receipts.append(receipt("pass" if passed else "fail", output, reason))
        except asyncio.CancelledError:
            raise
        except (ValueError, TypeError, KeyError, SyntaxError, RecursionError, MemoryError) as error:
            receipts.append(receipt("error", reason=str(error)[:1000]))
    return tuple(receipts)
