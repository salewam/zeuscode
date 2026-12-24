"""Candidate validation through check_runtime only; no host execution.

async validate(kind, answer, fixture) returns a JSON-compatible receipt.
kind: python/sql. answer: unchanged source/query, with no fence extraction.
Python fixture: tests (nonempty Python source).
SQL fixture: tables=[{name, columns:[[name, SQLite_type], ...], rows:[...]}],
             expected_rows (list of lists), optional expected_columns (list).
Both: timeout_seconds (positive finite number, default 10).
SQL expected values stay outside execution. Order and cell types are exact.
Python success is observed_pass, verified=False, not independent proof.
"""

import asyncio
import json
import math
import time


def _receipt(kind, status, *, error=None, error_kind=None, observation=None,
             verified=False, columns_checked=False):
    return {
        'kind': kind if isinstance(kind, str) else None,
        'status': status,
        'error': error,
        'error_kind': error_kind,
        'observation': observation,
        'verified': verified,
        'evidence_scope': ('sql_fixture_result' if kind == 'sql'
                           else 'python_execution_observation' if kind == 'python'
                           else None),
        'columns_checked': columns_checked,
    }


def _rows_equal(actual, expected):
    return (
        isinstance(actual, list)
        and len(actual) == len(expected)
        and all(
            isinstance(row, list)
            and len(row) == len(wanted)
            and all(type(cell) is type(target) and cell == target
                    for cell, target in zip(row, wanted))
            for row, wanted in zip(actual, expected)
        )
    )


async def validate(kind, answer, fixture):
    """Observe unchanged candidate execution and compare SQL outside runtime."""
    if kind not in ('python', 'sql') or not isinstance(answer, str):
        return _receipt(kind, 'error', error='Expected python/sql and a text answer',
                        error_kind='input')
    if not isinstance(fixture, dict):
        return _receipt(kind, 'error', error='fixture must be a dictionary',
                        error_kind='input')
    timeout = fixture.get('timeout_seconds', 10)
    if (type(timeout) not in (int, float) or not math.isfinite(timeout)
            or timeout <= 0):
        return _receipt(kind, 'error', error='timeout_seconds must be positive and finite',
                        error_kind='input')
    if kind == 'python':
        tests = fixture.get('tests')
        if not isinstance(tests, str) or not tests.strip():
            return _receipt(kind, 'error', error='fixture.tests must contain Python tests',
                            error_kind='input')
        payload = {'source': answer, 'tests': tests}
    else:
        tables = fixture.get('tables')
        expected = fixture.get('expected_rows')
        columns_checked = 'expected_columns' in fixture
        if (not isinstance(tables, list) or not isinstance(expected, list)
                or not all(isinstance(row, list) for row in expected)
                or (columns_checked and not isinstance(fixture['expected_columns'], list))):
            return _receipt(kind, 'error', error='Invalid SQL tables or expected rows/columns',
                            error_kind='input')
        try:
            json.dumps(expected, allow_nan=False)
            if columns_checked:
                json.dumps(fixture['expected_columns'], allow_nan=False)
        except (TypeError, ValueError) as exc:
            return _receipt(kind, 'error', error=str(exc), error_kind='input')
        payload = {'sql': answer, 'tables': tables}

    try:
        from zeuscode_combo import check_runtime
        result = await check_runtime.execute(
            kind, payload, deadline=time.monotonic() + timeout,
        )
    except asyncio.CancelledError:
        return _receipt(kind, 'cancelled', error='Validation cancelled',
                        error_kind='environment')
    except Exception as exc:
        return _receipt(kind, 'error', error=f'{type(exc).__name__}: {exc}',
                        error_kind='environment')

    try:
        observation = {
            'status': result.status,
            'value': result.value,
            'output': result.output,
            'reason': result.reason,
        }
        # Reject rather than stringify values that cannot be faithfully returned.
        json.dumps(observation, allow_nan=False)
    except (AttributeError, TypeError, ValueError) as exc:
        return _receipt(kind, 'error', error=f'Invalid runtime observation: {exc}',
                        error_kind='protocol')
    status = observation['status']
    if status != 'completed':
        mapping = {
            'fail': ('failed', 'candidate'),
            'error': ('error', 'runtime'),
            'blocked': ('blocked', 'environment'),
            'cancelled': ('cancelled', 'environment'),
        }
        if not isinstance(status, str) or status not in mapping:
            return _receipt(kind, 'error', error='Unknown runtime status',
                            error_kind='protocol', observation=observation)
        verdict, origin = mapping[status]
        return _receipt(kind, verdict, error=observation['reason'] or f'Runtime status: {status}',
                        error_kind=origin, observation=observation)
    if kind == 'python':
        return _receipt(kind, 'observed_pass', observation=observation)

    value = observation['value']
    if (not isinstance(value, dict) or not isinstance(value.get('rows'), list)
            or not isinstance(value.get('columns'), list)
            or not all(isinstance(row, list) and len(row) == len(value['columns'])
                       for row in value['rows'])):
        return _receipt(kind, 'error', error='Runtime SQL value must contain columns and rows',
                        error_kind='protocol', observation=observation)
    matches = _rows_equal(value['rows'], expected)
    if columns_checked:
        matches = matches and value['columns'] == fixture['expected_columns']
    return _receipt(
        kind, 'passed' if matches else 'failed',
        error=None if matches else 'SQL result differs from fixture expectations',
        error_kind=None if matches else 'comparison',
        observation=observation, verified=matches, columns_checked=columns_checked,
    )
