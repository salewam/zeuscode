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
FUNCTION = "summarize_payments"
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
            or len(args.args) != 1 or args.args[0].arg != "payments"
            or args.args[0].annotation is not None or args.vararg
            or args.kwarg or args.kwonlyargs or args.defaults or args.kw_defaults):
        raise ValueError("Required signature: def summarize_payments(payments)")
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


def cases(function):
    mixed = [{"account": "A", "amount": 120}, {"account": "B", "amount": 50},
             {"account": "A", "amount": 30}, {"account": "zero", "amount": 0},
             {"account": "negative", "amount": -90}]
    expected = {"total": 200, "count": 3, "by_account": {"A": 150, "B": 50}}
    empty = {"total": 0, "count": 0, "by_account": {}}
    ignored = [{"account": "X", "amount": 0}, {"account": "Y", "amount": -1}]
    specs = [
        ("list_mixed", mixed, "list", expected),
        ("generator_mixed", mixed, "generator", expected),
        ("one_shot_mixed", mixed, "one_shot", expected),
        ("empty_list", [], "list", empty),
        ("empty_generator", [], "generator", empty),
        ("empty_one_shot", [], "one_shot", empty),
        ("nonpositive_list", ignored, "list", empty),
        ("nonpositive_generator", ignored, "generator", empty),
        ("single_positive", [{"account": "solo", "amount": 7}], "generator", {"total": 7, "count": 1, "by_account": {"solo": 7}}),
        ("large_exact_integers", [{"account": "big", "amount": 9007199254740993}, {"account": "big", "amount": 2}], "generator", {"total": 9007199254740995, "count": 2, "by_account": {"big": 9007199254740995}}),
        ("unicode_accounts", [{"account": "Счёт", "amount": 4}, {"account": "", "amount": 6}, {"account": "Счёт", "amount": 1}], "one_shot", {"total": 11, "count": 3, "by_account": {"Счёт": 5, "": 6}}),
    ]
    checks, failures = [], []
    for name, template, mode, wanted in specs:
        rows = [dict(row) for row in template]
        before = [dict(row) for row in rows]
        source = rows if mode == "list" else ((row for row in rows) if mode == "generator" else OneShot(rows))
        try:
            actual = function(source)
            if type(actual) is not dict or set(actual) != {"total", "count", "by_account"}:
                raise AssertionError("Result must contain exactly total, count, by_account")
            if type(actual["total"]) is not int or type(actual["count"]) is not int:
                raise AssertionError("total and count must be integers")
            balances = actual["by_account"]
            if type(balances) is not dict or any(type(k) is not str or type(v) is not int for k, v in balances.items()):
                raise AssertionError("by_account must map strings to integers")
            if actual != wanted:
                raise AssertionError("Result differs from explicit expected value")
            if rows != before:
                raise AssertionError("Input records or their order were mutated")
            checks.append({"name": name, "passed": True})
        except Exception as exc:
            reason = type(exc).__name__ + ": " + str(exc)[:240]
            checks.append({"name": name, "passed": False})
            failures.append({"check": name, "reason": reason})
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
