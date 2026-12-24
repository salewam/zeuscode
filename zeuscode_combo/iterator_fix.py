"""Suggest an iterator-reuse fix from supplied function snippets only."""

import ast
import textwrap


def propose(rows: list[dict]) -> tuple[str, str, str, str] | None:
    """Return a unique proposal; never execute code or access project files.

    Each row contains path, line and code (the complete multiline function).
    Only an undecorated, unannotated, single-argument function whose sole
    statement returns two distinct named consumers of that argument qualifies.
    """
    proposal = None
    seen: set[tuple[str, int, str]] = set()
    for row in rows:
        if not isinstance(row, dict):
            return None
        path, line, code = row.get("path"), row.get("line"), row.get("code")
        if (
            not isinstance(path, str)
            or not path.endswith(".py")
            or type(line) is not int
            or line < 1
            or not isinstance(code, str)
        ):
            continue
        key = (path, line, code)
        if key in seen:
            continue
        seen.add(key)
        source = textwrap.dedent(code)
        try:
            module = ast.parse(source)
        except (SyntaxError, ValueError, RecursionError):
            continue
        if len(module.body) != 1 or not isinstance(module.body[0], ast.FunctionDef):
            continue
        function = module.body[0]
        args = function.args
        if (
            function.decorator_list
            or function.returns is not None
            or function.type_comment is not None
            or getattr(function, "type_params", ())
            or args.posonlyargs
            or len(args.args) != 1
            or args.args[0].annotation is not None
            or args.args[0].type_comment is not None
            or args.vararg is not None
            or args.kwonlyargs
            or args.kwarg is not None
            or args.defaults
            or len(function.body) != 1
        ):
            continue
        statement = function.body[0]
        if (
            not isinstance(statement, ast.Return)
            or statement.end_lineno != statement.lineno
            or statement.lineno == function.lineno
            or not isinstance(statement.value, ast.Tuple)
            or len(statement.value.elts) != 2
        ):
            continue
        parameter = args.args[0].arg
        calls = statement.value.elts
        if not all(
            isinstance(call, ast.Call)
            and isinstance(call.func, ast.Name)
            and len(call.args) == 1
            and isinstance(call.args[0], ast.Name)
            and call.args[0].id == parameter
            and not call.keywords
            for call in calls
        ):
            continue
        first, second = (call.func.id for call in calls)
        if first == second or parameter in (first, second):
            continue
        if function.name in (first, second, parameter):
            continue
        old = code.splitlines()[statement.lineno - 1].lstrip(" \t")
        if not old.startswith("return ") or any(char in old for char in "#;\\"):
            continue
        new = (
            f"return (lambda {parameter}: "
            f"({first}({parameter}), {second}({parameter})))((*{parameter},))"
        )
        if proposal is not None:
            return None
        proposal = path, old, new, _explanation(first, second, parameter, old, new)
    return proposal


def _explanation(first: str, second: str, parameter: str, old: str, new: str) -> str:
    reserved = {first, second, parameter}
    names = []
    for stem in ("_before", "_after", "_source"):
        name = stem
        while name in reserved:
            name += "_"
        reserved.add(name)
        names.append(name)
    before, after, source = names
    return (
        "Первый вызов исчерпывает одноразовый генератор, поэтому второй получает "
        "пустой ввод. Распаковка в (*параметр,) создаёт tuple ровно один раз; "
        "оба вызова получают один и тот же кортеж. Параметр lambda не перекрывает "
        "имена потребителей; имя встроенной функции tuple не используется. "
        "Дополнительная память O(n), время материализации O(n). "
        "Нужен конечный источник и потребители, принимающие неизменяемый кортеж. "
        "Источник теперь читается полностью до вызовов: порядок побочных "
        "эффектов и ошибок может измениться. Это предложение по синтаксису, "
        "а не доказательство совместимости потребителей.\n\n"
        "Самодостаточный тест на настоящем генераторе приведён ниже. "
        "Потребители здесь — примеры подсчёта оплаченных и ожидающих сумм, "
        "не реализации проекта. Тест не запускался.\n\n"
        "```python\n"
        f"def {first}(items):\n"
        "    total = 0\n"
        "    for item in items:\n"
        "        if item['status'] == 'paid':\n"
        "            total += item['amount']\n"
        "    return total\n\n"
        f"def {second}(items):\n"
        "    total = 0\n"
        "    for item in items:\n"
        "        if item['status'] == 'pending':\n"
        "            total += item['amount']\n"
        "    return total\n\n"
        f"def {before}({parameter}):\n"
        f"    {old}\n\n"
        f"def {after}({parameter}):\n"
        f"    {new}\n\n"
        f"def {source}():\n"
        "    yield {'status': 'paid', 'amount': 10}\n"
        "    yield {'status': 'pending', 'amount': 20}\n\n"
        f"assert {before}({source}()) == (10, 0)\n"
        f"assert {after}({source}()) == (10, 20)\n"
        "```"
    )
