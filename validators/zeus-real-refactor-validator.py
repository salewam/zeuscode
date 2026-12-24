#!/usr/bin/env python3
"""Usage: python3 validator.py evidence.json (unchanged assistant text in answer).
Candidate code is AST-restricted and executed only in a resource-limited child.
This stdlib harness is not a general-purpose OS sandbox or proof of synergy.
"""
import ast
import json
from pathlib import Path
import re
import subprocess
import sys

MAX_EVIDENCE = 1_048_576
MAX_CODE = 20_000
FUNCTION = "compact_events"
BUILTINS = {
    "sum": sum, "len": len, "list": list, "tuple": tuple, "dict": dict,
    "set": set, "sorted": sorted, "min": min, "max": max, "abs": abs,
    "enumerate": enumerate, "zip": zip, "range": range, "int": int,
    "bool": bool, "iter": iter, "next": next, "all": all, "any": any,
}
METHODS = {"append", "extend", "get", "items", "keys", "values", "sort",
           "copy", "count", "index", "add", "update", "setdefault"}
NODES = (
    ast.Module, ast.FunctionDef, ast.arguments, ast.arg, ast.Return,
    ast.Assign, ast.AugAssign, ast.For, ast.If, ast.Expr, ast.Pass,
    ast.Break, ast.Continue, ast.Name, ast.Load, ast.Store, ast.Constant,
    ast.List, ast.Tuple, ast.Dict, ast.Set, ast.Subscript, ast.Slice,
    ast.Call, ast.keyword, ast.Attribute, ast.BinOp, ast.UnaryOp,
    ast.BoolOp, ast.Compare, ast.IfExp, ast.ListComp, ast.SetComp,
    ast.DictComp, ast.GeneratorExp, ast.comprehension,
    ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod,
    ast.UAdd, ast.USub, ast.Not, ast.And, ast.Or,
    ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE,
    ast.In, ast.NotIn, ast.Is, ast.IsNot,
)


def extract(answer):
    if not isinstance(answer, str):
        raise ValueError("answer must be the unchanged assistant response string")
    text = answer.strip()
    if text.startswith("{"):
        obj = json.loads(text)
        if not isinstance(obj, dict) or set(obj) != {"code"}:
            raise ValueError("JSON answer must contain only code")
        code = obj["code"]
    else:
        match = re.fullmatch(r"```python[ \t]*\r?\n(.*?)\r?\n```", text, re.DOTALL)
        if not match:
            raise ValueError("Expected exactly one Python block or a code JSON object")
        code = match.group(1)
    if not isinstance(code, str) or not code.strip() or len(code.encode("utf-8")) > MAX_CODE:
        raise ValueError("Missing code or code exceeds size limit")
    return code


def check_ast(code):
    tree = ast.parse(code, mode="exec")
    if len(tree.body) != 1 or not isinstance(tree.body[0], ast.FunctionDef):
        raise ValueError("Exactly one function is required; no top-level execution")
    fn = tree.body[0]
    args = fn.args
    if (fn.name != FUNCTION or fn.decorator_list or fn.returns is not None
            or getattr(fn, "type_params", []) or args.posonlyargs
            or len(args.args) != 1 or args.args[0].arg != "events"
            or args.args[0].annotation is not None or args.vararg
            or args.kwarg or args.kwonlyargs or args.defaults or args.kw_defaults):
        raise ValueError("Required signature: def compact_events(events)")
    nodes = list(ast.walk(tree))
    if len(nodes) > 2500:
        raise ValueError("AST exceeds node limit")
    method_calls = {id(n.func) for n in nodes if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
    for node in nodes:
        if not isinstance(node, NODES):
            raise ValueError("Disallowed syntax: " + type(node).__name__)
        if isinstance(node, ast.FunctionDef) and node is not fn:
            raise ValueError("Nested functions are not allowed")
        if isinstance(node, ast.Name):
            if node.id.startswith("_") or node.id == FUNCTION:
                raise ValueError("Private names and recursion are not allowed")
            if isinstance(node.ctx, ast.Store) and node.id in BUILTINS:
                raise ValueError("Built-in names cannot be overwritten")
        if isinstance(node, ast.Attribute):
            if node.attr not in METHODS or id(node) not in method_calls:
                raise ValueError("Only approved container method calls are allowed")
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                if node.func.id not in BUILTINS:
                    raise ValueError("Unapproved function: " + node.func.id)
            elif not isinstance(node.func, ast.Attribute):
                raise ValueError("Indirect function calls are not allowed")
            if any(k.arg is None for k in node.keywords):
                raise ValueError("Keyword unpacking is not allowed")
        if isinstance(node, ast.comprehension) and node.is_async:
            raise ValueError("Async comprehensions are not allowed")
    return tree


def limits():
    import resource
    resource.setrlimit(resource.RLIMIT_CPU, (2, 2))
    resource.setrlimit(resource.RLIMIT_AS, (256 * 1024 * 1024, 256 * 1024 * 1024))
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    _, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    n = 32 if hard == resource.RLIM_INFINITY else min(32, hard)
    resource.setrlimit(resource.RLIMIT_NOFILE, (n, n))


class OneShot:
    def __init__(self, rows):
        self.rows = rows
        self.iterations = 0

    def __iter__(self):
        self.iterations += 1
        if self.iterations != 1:
            raise RuntimeError("Input iterable consumed more than once")
        return (row for row in self.rows)


class StreamingRecord(dict):
    def __init__(self, row):
        super().__init__(row)
        self.observed = False
        self.sealed = False

    def touch(self):
        if self.sealed:
            raise AssertionError("Input record read after advancing iterable")
        self.observed = True

    def __getitem__(self, key):
        self.touch()
        return super().__getitem__(key)

    def __contains__(self, key):
        self.touch()
        return super().__contains__(key)

    def __iter__(self):
        self.touch()
        return super().__iter__()

    def get(self, *args):
        self.touch()
        return super().get(*args)

    def items(self):
        self.touch()
        return super().items()

    def keys(self):
        self.touch()
        return super().keys()

    def values(self):
        self.touch()
        return super().values()

    def copy(self):
        self.touch()
        return super().copy()


class StreamingEvents:
    def __init__(self, rows):
        self.rows = rows
        self.started = False

    def __iter__(self):
        if self.started:
            raise RuntimeError("Input iterable consumed more than once")
        self.started = True
        return self.stream()

    def stream(self):
        for row in self.rows:
            yield row
            if not row.observed:
                raise AssertionError("Input buffered without processing each record")
            row.sealed = True


def cases(function):
    specifications = [
        ("empty", [], []),
        ("first_seen_order", [{"key": "z", "value": 1}, {"key": "a", "value": 2}, {"key": "m", "value": 3}], [{"key": "z", "value": 1}, {"key": "a", "value": 2}, {"key": "m", "value": 3}]),
        ("duplicate_latest", [{"key": "b", "value": 1}, {"key": "a", "value": 2}, {"key": "b", "value": 9}], [{"key": "b", "value": 9}, {"key": "a", "value": 2}]),
        ("explicit_none_replaces", [{"key": "x", "value": 8}, {"key": "x", "value": None}], [{"key": "x", "value": None}]),
        ("zero_replaces", [{"key": "x", "value": 8}, {"key": "x", "value": 0}], [{"key": "x", "value": 0}]),
        ("false_replaces", [{"key": "x", "value": 8}, {"key": "x", "value": False}], [{"key": "x", "value": False}]),
        ("missing_preserves_value", [{"key": "x", "value": 8}, {"key": "x"}], [{"key": "x", "value": 8}]),
        ("missing_preserves_none", [{"key": "x", "value": None}, {"key": "x"}], [{"key": "x", "value": None}]),
        ("missing_stays_missing", [{"key": "unset"}, {"key": "null", "value": None}], [{"key": "unset"}, {"key": "null", "value": None}]),
        ("missing_first_keeps_position", [{"key": "z"}, {"key": "a", "value": 2}, {"key": "z", "value": 7}], [{"key": "z", "value": 7}, {"key": "a", "value": 2}]),
        ("unicode", [{"key": "счёт", "value": "старое"}, {"key": "東京", "value": "日本"}, {"key": "счёт", "value": "новое"}], [{"key": "счёт", "value": "новое"}, {"key": "東京", "value": "日本"}]),
        ("empty_strings", [{"key": "", "value": "before"}, {"key": "", "value": ""}], [{"key": "", "value": ""}]),
        ("ignore_extra_fields", [{"key": "x", "value": 7, "ignored": "keep"}, {"key": "y", "ignored": False}], [{"key": "x", "value": 7}, {"key": "y"}]),
        ("integer_precision", [{"key": "big", "value": 9007199254740993}], [{"key": "big", "value": 9007199254740993}]),
    ]
    checks = []
    failures = []
    for case_name, template, expected in specifications:
        for mode in ("list", "generator", "one_shot", "streaming"):
            name = case_name + ":" + mode
            rows = [StreamingRecord(row) if mode == "streaming" else dict(row) for row in template]
            original_ids = [id(row) for row in rows]
            before = json.dumps(template, ensure_ascii=False, sort_keys=True)
            if mode == "list":
                source = rows
            elif mode == "generator":
                source = (row for row in rows)
            elif mode == "one_shot":
                source = OneShot(rows)
            else:
                source = StreamingEvents(rows)
            try:
                actual = function(source)
                if type(actual) is not list or len(actual) != len(expected):
                    raise AssertionError("Expected list with exactly one record per first-seen key")
                for item, wanted in zip(actual, expected):
                    if type(item) is not dict or set(item) != set(wanted):
                        raise AssertionError("Output fields differ: absent value must remain absent")
                    for field in wanted:
                        if type(item[field]) is not type(wanted[field]) or item[field] != wanted[field]:
                            raise AssertionError("Order, latest value or exact value type differs")
                    if id(item) in original_ids:
                        raise AssertionError("Output record aliases an input record")
                if len({id(item) for item in actual}) != len(actual):
                    raise AssertionError("Output records alias each other")
                if mode == "streaming" and any(not row.sealed for row in rows):
                    raise AssertionError("Input was not fully consumed")
                for row in rows:
                    if isinstance(row, StreamingRecord):
                        row.sealed = False
                if [id(row) for row in rows] != original_ids or json.dumps(rows, ensure_ascii=False, sort_keys=True) != before:
                    raise AssertionError("Input records or their order were mutated")
                checks.append({"name": name, "passed": True})
            except Exception as exc:
                checks.append({"name": name, "passed": False})
                failures.append({"check": name, "reason": type(exc).__name__ + ": " + str(exc)[:240]})
    return {"passed": not failures, "checks": checks, "failures": failures}


def worker():
    limits()
    payload = sys.stdin.buffer.read(MAX_CODE * 8 + 1)
    if len(payload) > MAX_CODE * 8:
        raise ValueError("Worker payload exceeds limit")
    code = json.loads(payload)["code"]
    if not isinstance(code, str) or len(code.encode("utf-8")) > MAX_CODE:
        raise ValueError("Invalid worker code")
    tree = check_ast(code)
    namespace = {"__builtins__": dict(BUILTINS)}
    exec(compile(tree, "<candidate>", "exec"), namespace, namespace)
    print(json.dumps(cases(namespace[FUNCTION]), ensure_ascii=False))
    return 0


def main():
    if len(sys.argv) != 2:
        raise ValueError("Usage: validator.py evidence.json")
    with Path(sys.argv[1]).open("rb") as stream:
        raw = stream.read(MAX_EVIDENCE + 1)
    if len(raw) > MAX_EVIDENCE:
        raise ValueError("Evidence exceeds size limit")
    evidence = json.loads(raw)
    if not isinstance(evidence, dict):
        raise ValueError("Evidence must be a JSON object")
    if evidence.get("status_code") != 200:
        raise ValueError("Evidence must record successful HTTP status_code 200")
    code = extract(evidence.get("answer"))
    check_ast(code)
    completed = subprocess.run(
        [sys.executable, "-I", "-S", str(Path(__file__).resolve()), "--worker"],
        input=json.dumps({"code": code}, ensure_ascii=False), text=True,
        capture_output=True, timeout=6, cwd="/", env={},
    )
    if completed.returncode != 0:
        raise ValueError("Isolated worker failed or exceeded limits; exit=" + str(completed.returncode))
    result = json.loads(completed.stdout)
    result["synergy_verified"] = False
    result["synergy_status"] = "requires separate process evidence; final code alone is insufficient"
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    try:
        exit_code = worker() if sys.argv[1:] == ["--worker"] else main()
    except Exception as error:
        print(json.dumps({"passed": False, "checks": [], "failures": [{"check": "validation", "reason": type(error).__name__ + ": " + str(error)[:300]}], "synergy_verified": False}, ensure_ascii=False))
        exit_code = 1
    sys.exit(exit_code)
