#!/usr/bin/env python3
"""Validate one answer with a private in-memory SQLite fixture, never Python exec.

Usage: python3 zeus-real-sql-validator.py evidence.json
Only functional correctness is assessed; collaboration requires separate evidence.
"""

import json
import math
import re
import sqlite3
import sys
from pathlib import Path


CUSTOMERS = (
    (1, "Анна"), (2, "Борис"), (3, "Вера"), (4, "Глеб"),
    (5, "Дина"), (6, "Егор"), (7, "Жанна"), (8, "Анна"),
)
ORDERS = (
    (101, 1, "paid", 250),
    (102, 1, "paid", 250),
    (103, 1, "paid", None),
    (104, 1, "cancelled", 9000),
    (105, 2, "paid", 500),
    (106, 2, "cancelled", 700),
    (107, 3, "cancelled", 999),
    (108, 5, "paid", None),
    (109, 6, "paid", 0),
    (110, 7, "paid", 125),
    (111, 8, "paid", 250),
    (112, None, "paid", 777),
)
EXPECTED_COLUMNS = ("client_id", "client_name", "paid_total")
# Deliberately explicit: no SQL-derived oracle and no model-provided expected data.
EXPECTED_ROWS = (
    (1, "Анна", 500),
    (2, "Борис", 500),
    (8, "Анна", 250),
    (7, "Жанна", 125),
    (3, "Вера", 0),
    (4, "Глеб", 0),
    (5, "Дина", 0),
    (6, "Егор", 0),
)
SAFE_FUNCTIONS = frozenset({
    "sum", "total", "coalesce", "ifnull", "nullif", "count", "max", "min",
    "abs", "round", "typeof", "iif", "likely", "unlikely", "likelihood",
})
SQL_BYTES_LIMIT = 16384
EVIDENCE_BYTES_LIMIT = 2 * 1024 * 1024
VM_STEPS_LIMIT = 50000
VM_PROGRESS_INTERVAL = 100


def main():
    checks = {}
    failures = []
    report = {
        "passed": False,
        "checks": checks,
        "failures": failures,
        "process_review": {
            "assessment": "not_assessed",
            "reason": "SQL correctness does not establish planning, independent review or synergy.",
            "required_evidence": ["observable join/grouping plan", "observable edge-case review"],
        },
    }

    def check(name, passed, failure):
        checks[name] = bool(passed)
        if not passed:
            failures.append(failure)
        return bool(passed)

    def finish():
        report["passed"] = bool(checks) and all(checks.values()) and not failures
        print(json.dumps(report, ensure_ascii=False, allow_nan=False))
        return 0 if report["passed"] else 1

    if not check("invocation", len(sys.argv) == 2, "Expected one evidence.json path"):
        return finish()
    try:
        # Reading the explicitly supplied evidence is the validator's sole file input.
        # No SQL text, fixture path, extension or source field is executed/opened.
        with Path(sys.argv[1]).open("rb") as handle:
            raw = handle.read(EVIDENCE_BYTES_LIMIT + 1)
        if not check("evidence_size", len(raw) <= EVIDENCE_BYTES_LIMIT, "Evidence exceeds 2 MiB"):
            return finish()
        evidence = json.loads(raw)
    except (OSError, ValueError, UnicodeError, RecursionError) as exc:
        check("evidence_json", False, "Cannot read evidence JSON: " + type(exc).__name__)
        return finish()

    if not check("evidence_object", isinstance(evidence, dict), "Evidence must be an object"):
        return finish()
    check("evidence_fields", all(key in evidence for key in (
        "goal", "status_code", "metadata", "answer", "source"
    )), "Missing required evidence fields")
    status = evidence.get("status_code")
    check("http_success", type(status) is int and 200 <= status < 300,
          "status_code must be a successful HTTP status")
    check("goal_present", isinstance(evidence.get("goal"), str) and bool(evidence["goal"].strip()),
          "Evidence must preserve the goal")
    answer = evidence.get("answer")
    if not check("answer_string", isinstance(answer, str), "Answer must be a SQL string"):
        return finish()
    try:
        answer_size = len(answer.encode("utf-8"))
    except UnicodeError:
        check("answer_encoding", False, "Answer is not valid UTF-8")
        return finish()
    if not check("sql_size", answer_size <= SQL_BYTES_LIMIT, "SQL exceeds 16 KiB"):
        return finish()
    if not check("single_select_format", re.match(r"\s*SELECT\b", answer, re.IGNORECASE) is not None,
                 "Answer must start with SELECT, without Markdown or commentary"):
        return finish()

    connection = None
    denied_actions = []
    progress_calls = 0

    def authorize(action, arg1, arg2, database, origin):
        if action == sqlite3.SQLITE_SELECT:
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_READ:
            if database == "main" and arg1 in {"customers", "orders"}:
                return sqlite3.SQLITE_OK
        elif action == sqlite3.SQLITE_FUNCTION:
            function = (arg2 or arg1 or "").lower()
            if function in SAFE_FUNCTIONS:
                return sqlite3.SQLITE_OK
        # Default-deny covers INSERT/UPDATE/DELETE/DDL, ATTACH/DETACH, PRAGMA,
        # transactions, recursive queries, catalog reads and all other functions,
        # including load_extension/readfile/writefile and table-valued PRAGMAs.
        if len(denied_actions) < 8:
            denied_actions.append(action)
        return sqlite3.SQLITE_DENY

    def progress():
        nonlocal progress_calls
        progress_calls += 1
        return int(progress_calls * VM_PROGRESS_INTERVAL >= VM_STEPS_LIMIT)

    try:
        connection = sqlite3.connect(":memory:")
        # No disk database or extension is attached or loaded. Temp sorts stay in memory.
        connection.execute("PRAGMA temp_store = MEMORY")
        connection.execute("PRAGMA foreign_keys = ON")
        if hasattr(connection, "enable_load_extension"):
            connection.enable_load_extension(False)
        connection.execute("CREATE TABLE customers(id INTEGER PRIMARY KEY, name TEXT NOT NULL)")
        connection.execute(
            "CREATE TABLE orders(id INTEGER PRIMARY KEY, "
            "customer_id INTEGER REFERENCES customers(id), "
            "status TEXT NOT NULL CHECK(status IN ('paid','cancelled')), amount INTEGER)"
        )
        connection.executemany("INSERT INTO customers VALUES (?, ?)", CUSTOMERS)
        connection.executemany("INSERT INTO orders VALUES (?, ?, ?, ?)", ORDERS)
        connection.commit()
        connection.execute("PRAGMA query_only = ON")
        # Python 3.11+ provides setlimit; authorizer/progress/fetch bounds also apply
        # on older Python versions. No replacement function is registered.
        if hasattr(connection, "setlimit"):
            for category, maximum in (
                (sqlite3.SQLITE_LIMIT_LENGTH, 65536),
                (sqlite3.SQLITE_LIMIT_SQL_LENGTH, SQL_BYTES_LIMIT),
                (sqlite3.SQLITE_LIMIT_COLUMN, 32),
                (sqlite3.SQLITE_LIMIT_EXPR_DEPTH, 64),
                (sqlite3.SQLITE_LIMIT_COMPOUND_SELECT, 16),
                (sqlite3.SQLITE_LIMIT_ATTACHED, 0),
                (sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 0),
                (sqlite3.SQLITE_LIMIT_VDBE_OP, 50000),
            ):
                connection.setlimit(category, maximum)
        connection.set_authorizer(authorize)
        connection.set_progress_handler(progress, VM_PROGRESS_INTERVAL)
        # execute(), not executescript(): SQLite rejects multiple statements.
        cursor = connection.execute(answer)
        columns = tuple(column[0] for column in (cursor.description or ()))
        rows = cursor.fetchmany(len(EXPECTED_ROWS) + 1)
        check("sql_execution", True, "SQL execution failed")
        check("columns", columns == EXPECTED_COLUMNS, "Incorrect column names or order")
        check("row_count", len(rows) == len(EXPECTED_ROWS), "Expected exactly eight customer rows")
        well_typed = all(
            len(row) == 3 and type(row[0]) is int and isinstance(row[1], str)
            and type(row[2]) in (int, float) and math.isfinite(row[2])
            for row in rows
        )
        check("result_types", well_typed, "Expected integer customer id, text name and finite numeric total")
        check("exact_ordered_rows", tuple(rows) == EXPECTED_ROWS,
              "Rows, totals or required tie-break ordering differ from the explicit oracle")
        if well_typed:
            report["actual_rows"] = rows
        report["expected_rows"] = EXPECTED_ROWS
    except (sqlite3.Error, MemoryError, OverflowError) as exc:
        check("sql_execution", False, "SQLite rejected or interrupted SQL: " + type(exc).__name__)
        report["sqlite_error"] = str(exc)[:300]
    finally:
        if connection is not None:
            connection.close()
    check("authorizer_allowed", not denied_actions, "Forbidden SQLite operation or function requested")
    check("vm_budget", progress_calls * VM_PROGRESS_INTERVAL < VM_STEPS_LIMIT,
          "SQLite VM step limit reached")
    report["vm_progress_callbacks"] = progress_calls
    report["denied_action_codes"] = denied_actions
    return finish()


if __name__ == "__main__":
    sys.exit(main())
