"""Conservative static analysis of simple functions on an empty list."""

import ast


class _Unknown(Exception):
    pass


class _IndexFailure(Exception):
    pass


class _Returned(Exception):
    def __init__(self, value):
        self.value = value


def _expr(node, env):
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        if node.id not in env:
            raise _Unknown
        return env[node.id]
    if isinstance(node, (ast.List, ast.Tuple)):
        values = [_expr(item, env) for item in node.elts]
        return values if isinstance(node, ast.List) else tuple(values)
    if isinstance(node, ast.UnaryOp):
        value = _expr(node.operand, env)
        if isinstance(node.op, ast.Not):
            return not value
        if isinstance(node.op, ast.USub) and type(value) is int:
            return -value
        if isinstance(node.op, ast.UAdd) and type(value) is int:
            return value
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "len" and "len" not in env and len(node.args) == 1 and not node.keywords:
        value = _expr(node.args[0], env)
        if type(value) in (list, tuple, str):
            return len(value)
    if isinstance(node, ast.Subscript):
        value = _expr(node.value, env)
        index = _expr(node.slice, env)
        if type(value) in (list, tuple, str) and type(index) is int:
            try:
                return value[index]
            except IndexError:
                raise _IndexFailure from None
    if isinstance(node, ast.BoolOp):
        value = _expr(node.values[0], env)
        for item in node.values[1:]:
            if isinstance(node.op, ast.And) and not value:
                return value
            if isinstance(node.op, ast.Or) and value:
                return value
            value = _expr(item, env)
        return value
    if isinstance(node, ast.Compare) and len(node.ops) == 1:
        left, right = _expr(node.left, env), _expr(node.comparators[0], env)
        op = node.ops[0]
        if isinstance(op, ast.Eq):
            return left == right
        if isinstance(op, ast.NotEq):
            return left != right
        if isinstance(op, ast.Is):
            if left is None or right is None:
                return left is None and right is None
        if isinstance(op, ast.IsNot):
            if left is None or right is None:
                return not (left is None and right is None)
        if type(left) is int and type(right) is int:
            if isinstance(op, ast.Lt):
                return left < right
            if isinstance(op, ast.LtE):
                return left <= right
            if isinstance(op, ast.Gt):
                return left > right
            if isinstance(op, ast.GtE):
                return left >= right
    if isinstance(node, ast.IfExp):
        return _expr(node.body if _expr(node.test, env) else node.orelse, env)
    raise _Unknown


def _block(statements, env):
    for stmt in statements:
        if isinstance(stmt, ast.Return):
            raise _Returned(_expr(stmt.value, env) if stmt.value else None)
        if isinstance(stmt, ast.Raise):
            exc = stmt.exc
            if isinstance(exc, ast.Call) and not exc.args and not exc.keywords:
                exc = exc.func
            if isinstance(exc, ast.Name) and exc.id == "IndexError" and "IndexError" not in env and stmt.cause is None:
                raise _IndexFailure
            raise _Unknown
        if isinstance(stmt, ast.Assign):
            if any(not isinstance(target, ast.Name) for target in stmt.targets):
                raise _Unknown
            value = _expr(stmt.value, env)
            for target in stmt.targets:
                env[target.id] = value
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value:
            env[stmt.target.id] = _expr(stmt.value, env)
        elif isinstance(stmt, ast.If):
            _block(stmt.body if _expr(stmt.test, env) else stmt.orelse, env)
        elif isinstance(stmt, ast.Try):
            if stmt.finalbody:
                raise _Unknown
            try:
                _block(stmt.body, env)
            except _IndexFailure:
                for handler in stmt.handlers:
                    if handler.type is None or (isinstance(handler.type, ast.Name) and handler.type.id == "IndexError" and "IndexError" not in env):
                        if handler.name:
                            raise _Unknown
                        _block(handler.body, env)
                        break
                    if not isinstance(handler.type, ast.Name) or handler.type.id not in ("ValueError", "TypeError", "KeyError") or handler.type.id in env:
                        raise _Unknown
                else:
                    raise
            else:
                _block(stmt.orelse, env)
        elif isinstance(stmt, ast.Expr):
            _expr(stmt.value, env)
        elif isinstance(stmt, ast.Pass):
            continue
        else:
            raise _Unknown


def outcome(fn: ast.FunctionDef) -> str | None:
    """Return a proven outcome for one empty-list argument, or None if unknown."""
    args = fn.args
    positional = args.posonlyargs + args.args
    if len(positional) != 1 or args.vararg or args.kwarg or args.kwonlyargs:
        return None
    env = {positional[0].arg: []}
    # A name assigned anywhere in a function is local, even before assignment.
    if any(isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)) and node.id in {"len", "IndexError", "ValueError", "TypeError", "KeyError"} for node in ast.walk(fn)):
        return None
    try:
        _block(fn.body, env)
    except _IndexFailure:
        return "IndexError"
    except _Returned as result:
        value = result.value
        if value is None or type(value) in (bool, int, float, str, list, tuple):
            return repr(value)
        return None
    except (Exception, RecursionError):
        return None
    return "None"


def index_report(rows) -> str | None:
    """Describe proven outcomes for function snippets supplied as project rows."""
    findings = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("code"), str):
            continue
        path, line = row.get("path"), row.get("line")
        if not isinstance(path, str) or type(line) is not int or line < 1:
            continue
        try:
            tree = ast.parse(row["code"])
        except (SyntaxError, ValueError, RecursionError):
            continue
        for fn in tree.body:
            if not isinstance(fn, ast.FunctionDef):
                continue
            result = outcome(fn)
            if result is None:
                continue
            location = f"{path}:{line + fn.lineno - 1}"
            if result == "IndexError":
                reason = "обращение по индексу вызывает IndexError"
            else:
                reason = f"возвращает {result}"
            findings.append(f"{fn.name} ({location}): при пустом списке {reason}. Вывод относится только к разобранному коду и пустому списку.")
    return "\n".join(findings) or None
