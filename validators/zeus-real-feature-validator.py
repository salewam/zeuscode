#!/usr/bin/env python3
"""Validate actual range-parser answers, never agreement or claimed execution.

Usage: python3 zeus-real-feature-validator.py evidence.json
POSIX resource limits are required; unsupported platforms fail closed.
The neighbouring scenario JSON supplies only the expected goal, not executable code.
"""

import ast
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile


MAX_EVIDENCE_BYTES = 1_048_576
MAX_ANSWER_CHARS = 32_768
MAX_CODE_CHARS = 24_000
SAFE_BUILTINS = {
    'abs': abs, 'all': all, 'any': any, 'bool': bool, 'dict': dict,
    'enumerate': enumerate, 'frozenset': frozenset, 'int': int,
    'len': len, 'list': list, 'max': max, 'min': min, 'range': range,
    'reversed': reversed, 'set': set, 'sorted': sorted, 'str': str,
    'sum': sum, 'tuple': tuple, 'zip': zip, 'ValueError': ValueError,
    'TypeError': TypeError,
}
SAFE_METHODS = {
    'add', 'append', 'clear', 'copy', 'count', 'discard', 'endswith',
    'extend', 'fromkeys', 'get', 'index', 'isascii', 'isdecimal',
    'isdigit', 'isspace', 'items', 'join', 'keys', 'lstrip', 'partition',
    'pop', 'remove', 'replace', 'rpartition', 'rsplit', 'rstrip',
    'split', 'startswith', 'strip', 'update', 'values',
}
ALLOWED_NODES = (
    ast.Module, ast.FunctionDef, ast.arguments, ast.arg, ast.Return,
    ast.Assign, ast.AnnAssign, ast.AugAssign, ast.Expr, ast.If, ast.For,
    ast.While, ast.Break, ast.Continue, ast.Pass, ast.Raise, ast.Try,
    ast.ExceptHandler, ast.Assert, ast.Name, ast.Load, ast.Store,
    ast.Constant, ast.List, ast.Tuple, ast.Set, ast.Dict, ast.ListComp,
    ast.SetComp, ast.DictComp, ast.GeneratorExp, ast.comprehension,
    ast.Call, ast.keyword, ast.Attribute, ast.Subscript, ast.Slice,
    ast.JoinedStr, ast.FormattedValue,
    ast.Compare, ast.BoolOp, ast.BinOp, ast.UnaryOp, ast.IfExp,
    ast.And, ast.Or, ast.Not, ast.Add, ast.Sub, ast.Mult, ast.Div,
    ast.FloorDiv, ast.Mod, ast.UAdd, ast.USub, ast.Eq, ast.NotEq,
    ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.In, ast.NotIn, ast.Is,
    ast.IsNot,
)


def emit(passed, checks, failures):
    print(json.dumps({
        'passed': bool(passed),
        'checks': checks,
        'failures': failures,
        'synergy': {
            'status': 'not_evaluated',
            'reason': 'Behavioural correctness does not establish collaboration; inspect process_evidence/events independently.',
        },
    }, ensure_ascii=False))
    return 0 if passed else 1


def extract_code(answer):
    if not isinstance(answer, str) or len(answer) > MAX_ANSWER_CHARS:
        raise ValueError('answer must be bounded text')
    match = re.fullmatch(r'\s*```python[ \t]*\r?\n(.*?)\r?\n```\s*', answer, re.DOTALL)
    if match is None or '```' in match.group(1):
        raise ValueError('answer must contain exactly one python fence and no prose')
    code = match.group(1)
    if not code.strip() or len(code) > MAX_CODE_CHARS:
        raise ValueError('missing or oversized code')
    return code


def validate_ast(code):
    tree = ast.parse(code, mode='exec')
    nodes = list(ast.walk(tree))
    if len(nodes) > 2500:
        raise ValueError('AST too large')
    if len(tree.body) != 1 or not isinstance(tree.body[0], ast.FunctionDef):
        raise ValueError('exactly one top-level function is required')
    function = tree.body[0]
    if function.name != 'parse_ranges' or function.decorator_list:
        raise ValueError('unexpected function name or decorator')
    if getattr(function, 'type_params', []):
        raise ValueError('generic type parameters are not allowed')
    args = function.args
    if (args.posonlyargs or len(args.args) != 1 or args.args[0].arg != 'text'
            or args.vararg or args.kwarg or args.kwonlyargs or args.defaults
            or args.kw_defaults):
        raise ValueError('signature must have exactly one argument named text')
    annotation = args.args[0].annotation
    result_annotation = function.returns
    if not isinstance(annotation, ast.Name) or annotation.id != 'str':
        raise ValueError('text annotation must be str')
    if not (isinstance(result_annotation, ast.Subscript)
            and isinstance(result_annotation.value, ast.Name)
            and result_annotation.value.id == 'list'
            and isinstance(result_annotation.slice, ast.Name)
            and result_annotation.slice.id == 'int'):
        raise ValueError('return annotation must be list[int]')
    for node in nodes:
        if not isinstance(node, ALLOWED_NODES):
            raise ValueError('forbidden AST node: ' + type(node).__name__)
        if isinstance(node, ast.FunctionDef) and node is not function:
            raise ValueError('nested functions are forbidden')
        if isinstance(node, ast.Name):
            if node.id.startswith('__'):
                raise ValueError('dunder names are forbidden')
            if isinstance(node.ctx, ast.Store) and node.id in SAFE_BUILTINS:
                raise ValueError('rebinding builtins is forbidden')
        if isinstance(node, ast.Attribute) and node.attr not in SAFE_METHODS:
            raise ValueError('method is not allowlisted: ' + node.attr)
        if isinstance(node, ast.Call):
            if not isinstance(node.func, (ast.Name, ast.Attribute)):
                raise ValueError('indirect calls are forbidden')
            if isinstance(node.func, ast.Name) and node.func.id not in SAFE_BUILTINS:
                raise ValueError('call is not allowlisted: ' + node.func.id)
            if any(keyword.arg is None for keyword in node.keywords):
                raise ValueError('keyword unpacking is forbidden')
        if isinstance(node, ast.comprehension) and node.is_async:
            raise ValueError('async comprehensions are forbidden')
        if isinstance(node, ast.Constant):
            if type(node.value) not in (str, int, float, bool, type(None)):
                raise ValueError('unsupported literal')
            if isinstance(node.value, str) and len(node.value) > 1000:
                raise ValueError('string literal too large')
            if type(node.value) is int and abs(node.value) > 100_000:
                raise ValueError('integer literal too large')
    return tree


def cases():
    positives = [
        ('empty', '', []),
        ('ascii_whitespace_only', ' \t\r\n ', []),
        ('zero', '0', [0]),
        ('single', '7', [7]),
        ('upper_endpoint', '999', [999]),
        ('leading_zeros', '000,001,01,1,099', [0, 1, 99]),
        ('ordinary_ranges', '1-3,5,8-9', [1, 2, 3, 5, 8, 9]),
        ('first_occurrence_order', '8-9,1-3,2,0,9', [8, 9, 1, 2, 3, 0]),
        ('overlap', '3-5,1-4,5-6', [3, 4, 5, 1, 2, 6]),
        ('singleton_range', '2-2,0-0', [2, 0]),
        ('all_allowed_whitespace', ' \t1 \r-\n 3 , \t0\r, 2\n', [1, 2, 3, 0]),
        ('maximum_range', '0-99', list(range(100))),
        ('high_maximum_range', '900-999', list(range(900, 1000))),
        ('maximum_tokens', ','.join(['7'] * 100), [7]),
        ('maximum_input_length', ' ' * 999 + '0', [0]),
        ('maximum_empty_length', '\t' * 1000, []),
        ('maximum_output', ','.join(str(i) + '-' + str(i + 99) for i in range(0, 1000, 100)), list(range(1000))),
        ('maximum_expansion_work', ','.join(['0-99'] * 100), list(range(100))),
    ]
    invalid = [
        ('descending_range', '3-1'),
        ('range_one_over_limit', '0-100'),
        ('high_range_one_over_limit', '899-999'),
        ('too_many_tokens', ','.join(['7'] * 101)),
        ('input_one_over_limit', ' ' * 1000 + '0'),
        ('empty_input_over_limit', ' ' * 1001),
        ('out_of_bounds_number', '1000'),
        ('out_of_bounds_range_endpoint', '998-1000'),
        ('too_many_leading_zeros', '0000'),
        ('negative_number', '-1'),
        ('plus_number', '+1'),
        ('decimal_number', '1.0'),
        ('scientific_number', '1e2'),
        ('underscored_number', '1_0'),
        ('bad_token', 'abc'),
        ('invalid_after_valid', '1-3,bad'),
        ('empty_middle', '1,,2'),
        ('empty_leading', ',1'),
        ('empty_trailing', '1,'),
        ('whitespace_empty_token', '1, \t,2'),
        ('comma_only', ','),
        ('extra_hyphen', '1-2-3'),
        ('double_hyphen', '1--2'),
        ('missing_end', '1-'),
        ('missing_start', '-2'),
        ('spaces_inside_number', '1 2'),
        ('linebreak_inside_number', '1\n2'),
        ('arabic_digits', '\u0661'),
        ('fullwidth_digits', '\uff11-\uff12'),
        ('superscript_digit', '\u00b2'),
        ('unicode_dash', '1\u20132'),
        ('nbsp_whitespace', '\u00a01\u00a0'),
        ('vertical_tab', '\v1'),
        ('form_feed', '1\f'),
        ('nul_character', '1\x00'),
    ]
    return ([(name, text, expected, False) for name, text, expected in positives]
            + [(name, text, None, True) for name, text in invalid])


def child_main():
    checks = []
    failures = []
    try:
        import resource
        resource.setrlimit(resource.RLIMIT_CPU, (2, 2))
        resource.setrlimit(resource.RLIMIT_AS, (512 * 1024 * 1024, 512 * 1024 * 1024))
        resource.setrlimit(resource.RLIMIT_FSIZE, (65536, 65536))
        resource.setrlimit(resource.RLIMIT_NOFILE, (32, 32))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        payload = sys.stdin.buffer.read(MAX_ANSWER_CHARS + 4097)
        if len(payload) > MAX_ANSWER_CHARS + 4096:
            raise ValueError('child payload too large')
        code = json.loads(payload)['code']
        if not isinstance(code, str) or len(code) > MAX_CODE_CHARS:
            raise ValueError('invalid child code')
        tree = validate_ast(code)
        namespace = {'__builtins__': dict(SAFE_BUILTINS)}
        exec(compile(tree, '<submitted-answer>', 'exec'), namespace, namespace)
        function = namespace['parse_ranges']
        for name, text, expected, invalid in cases():
            try:
                actual = function(text)
                if invalid:
                    passed = False
                    reason = 'Expected ValueError, but function returned'
                else:
                    passed = (type(actual) is list and len(actual) == len(expected)
                              and all(type(value) is int for value in actual)
                              and actual == expected)
                    reason = '' if passed else 'Returned value, element types, order or duplicates differ'
            except BaseException as error:
                passed = invalid and type(error) is ValueError
                reason = '' if passed else 'Unexpected exception: ' + type(error).__name__
            checks.append({'id': name, 'passed': passed})
            if not passed:
                failures.append({'id': name, 'reason': reason})
        return emit(not failures, checks, failures)
    except BaseException as error:
        return emit(False, checks, [{'id': 'child_setup_or_execution', 'reason': type(error).__name__}])


def parent_main(evidence_path):
    checks = []
    try:
        with open(evidence_path, 'rb') as handle:
            raw = handle.read(MAX_EVIDENCE_BYTES + 1)
        if len(raw) > MAX_EVIDENCE_BYTES:
            raise ValueError('evidence too large')
        evidence = json.loads(raw)
        if not isinstance(evidence, dict):
            raise ValueError('evidence must be an object')
        scenario_path = Path(__file__).resolve().with_name('zeus-real-feature.json')
        with scenario_path.open(encoding='utf-8') as handle:
            scenario = json.load(handle)
        if evidence.get('goal') != scenario['goal']:
            raise ValueError('evidence goal must match the scenario exactly')
        status = evidence.get('status_code')
        if type(status) is not int or not 200 <= status < 300:
            raise ValueError('evidence must have a successful integer status_code')
        checks.append({'id': 'evidence_envelope', 'passed': True})
        code = extract_code(evidence.get('answer'))
        validate_ast(code)
        checks.append({'id': 'format_and_ast', 'passed': True})
        if os.name != 'posix':
            raise ValueError('POSIX resource limits are required')
        with tempfile.TemporaryDirectory(prefix='range-feature-validator-') as directory:
            result = subprocess.run(
                [sys.executable, '-I', '-S', str(Path(__file__).resolve()), '--child'],
                input=json.dumps({'code': code}, ensure_ascii=False).encode('utf-8'),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=directory,
                env={},
                close_fds=True,
                start_new_session=True,
                timeout=5,
                check=False,
            )
        if len(result.stdout) > 65536 or len(result.stderr) > 65536:
            raise ValueError('child output exceeded limit')
        try:
            report = json.loads(result.stdout)
        except (ValueError, UnicodeError):
            return emit(False, checks, [{'id': 'child_process', 'reason': 'No valid report; exit=' + str(result.returncode)}])
        if not isinstance(report, dict) or not isinstance(report.get('checks'), list) or not isinstance(report.get('failures'), list):
            raise ValueError('invalid child report')
        expected_ids = [case[0] for case in cases()]
        if [check.get('id') for check in report['checks']] != expected_ids:
            return emit(False, checks + report['checks'], report['failures'] + [{'id': 'coverage', 'reason': 'Child did not finish every required case'}])
        checks.extend(report['checks'])
        passed = (result.returncode == 0 and report.get('passed') is True
                  and not report['failures']
                  and all(check.get('passed') is True for check in checks))
        failures = report['failures']
        if not passed and not failures:
            failures = [{'id': 'child_process', 'reason': 'Inconsistent report or nonzero exit'}]
        return emit(passed, checks, failures)
    except subprocess.TimeoutExpired:
        return emit(False, checks, [{'id': 'child_timeout', 'reason': 'Execution exceeded five seconds'}])
    except (Exception, KeyboardInterrupt) as error:
        return emit(False, checks, [{'id': 'validation', 'reason': str(error)[:300], 'type': type(error).__name__}])


if __name__ == '__main__':
    if len(sys.argv) == 2 and sys.argv[1] == '--child':
        raise SystemExit(child_main())
    if len(sys.argv) != 2:
        raise SystemExit(emit(False, [], [{'id': 'usage', 'reason': 'Expected one evidence.json path'}]))
    raise SystemExit(parent_main(sys.argv[1]))
