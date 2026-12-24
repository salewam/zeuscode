"""Bounded collaboration: provider identity is never evidence."""

import ast
import asyncio
import hashlib
import json
import re
import math
from dataclasses import dataclass, replace
from typing import Awaitable, Callable


@dataclass(frozen=True)
class Check:
    id: str
    kind: str
    payload: dict
    expected: object = None
    origin: str = "model"

    @property
    def fingerprint(self) -> str:
        definition = {"id": self.id, "kind": self.kind, "payload": self.payload,
                      "expected": self.expected, "origin": self.origin}
        canonical = json.dumps(definition, sort_keys=True, separators=(",", ":"),
                               ensure_ascii=False, allow_nan=False)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Request:
    goal: str
    context: str = ""
    constraints: tuple[str, ...] = ()
    allow_external: bool = False
    task_id: str = ""
    revision: int = 0
    output_format: str = "text"
    checks: tuple[Check, ...] = ()
    deadline: float | None = None
    calls_used: int = 0
    participation: str = "joint"


@dataclass(frozen=True)
class Candidate:
    id: str
    actor: str
    revision: int
    text: str

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Evidence:
    check_id: str
    artifact_sha256: str
    status: str
    output: str = ""
    reason: str = ""
    origin: str = "model"
    check_sha256: str = ""


@dataclass(frozen=True)
class Reply:
    status: str
    text: str
    steps: tuple[str, ...] = ()
    reason: str = ""
    issues: tuple[str, ...] = ()
    checks: tuple[Check, ...] = ()


@dataclass(frozen=True)
class Event:
    actor: str
    phase: str
    status: str
    text: str
    subtask: str = ""
    reason: str = ""
    candidate: Candidate | None = None
    issues: tuple[str, ...] = ()
    checks: tuple[Check, ...] = ()


@dataclass(frozen=True)
class Turn:
    actor: str
    phase: str
    request: Request
    subtask: str = ""
    history: tuple[Event, ...] = ()
    candidate: Candidate | None = None
    evidence: tuple[Evidence, ...] = ()
    checks: tuple[Check, ...] = ()


@dataclass(frozen=True)
class Result:
    status: str
    answer: str
    events: tuple[Event, ...]
    calls: int
    reason: str = ""
    evidence: tuple[Evidence, ...] = ()
    disagreements: tuple[str, ...] = ()
    participation: str = "joint"

    @property
    def identity(self) -> str:
        return "ЗЕВСКОД"


class ProviderFailure(Exception):
    def __init__(self, reason: str):
        self.reason = reason if reason in {
            "auth", "quota", "network", "provider_response", "truncated"
        } else "provider_response"
        super().__init__(self.reason)


class _Stopped(Exception):
    def __init__(self, status: str, reason: str, answer: str = ""):
        self.status, self.reason, self.answer = status, reason, answer
        super().__init__(reason)


def _text(value: object, limit: int, *, empty: bool = False) -> bool:
    return isinstance(value, str) and len(value) <= limit and (empty or bool(value.strip()))


def _valid_checks(checks: object, *, allow_replays: bool = False) -> bool:
    if not isinstance(checks, tuple) or len(checks) > 6:
        return False
    ids = {}
    for item in checks:
        if not (isinstance(item, Check) and _text(item.id, 100)
                and isinstance(item.kind, str)
                and item.kind in {"python", "numbers", "sql", "file", "references"}
                and isinstance(item.payload, dict) and isinstance(item.origin, str)
                and item.origin in {"model", "user", "independent"}):
            return False
        if item.kind == "references" and (item.origin not in {"user", "independent"}
                or item.payload != {"source": "request_context"} or item.expected is not None):
            return False
        try:
            if len(json.dumps([item.payload, item.expected], allow_nan=False)) > 24000:
                return False
            fingerprint = item.fingerprint
            if item.id in ids and (not allow_replays or ids[item.id] != fingerprint):
                return False
            ids[item.id] = fingerprint
        except (TypeError, ValueError, RecursionError):
            return False
    return True


def _python_text(text: str) -> str:
    if not text.lstrip().startswith("```"):
        return text
    block = re.fullmatch(r"```(?:python|py)?\s*\n(.*?)\n```", text.strip(), re.DOTALL)
    if block is None:
        raise ValueError("single_python_artifact_required")
    return block[1]


def _format_issue(text: str, output_format: str) -> str:
    """Check only the artifact envelope, never establish task correctness."""
    try:
        if output_format == "json":
            def object_pairs(pairs):
                result = {}
                for key, value in pairs:
                    if key in result:
                        raise ValueError("duplicate key")
                    result[key] = value
                return result

            def constant(value):
                raise ValueError("non-finite value")

            json.loads(text, object_pairs_hook=object_pairs, parse_constant=constant)
        elif output_format == "python":
            ast.parse(_python_text(text))
        elif output_format == "sql":
            # Mask strings/comments before checking statement prefixes. Semicolons
            # inside quoted data are not separators. This is not a SQL parser.
            parts = [[]]
            index = 0
            while index < len(text):
                if text.startswith("--", index):
                    end = text.find("\n", index + 2)
                    index = len(text) if end < 0 else end + 1
                    parts[-1].append(" ")
                elif text.startswith("/*", index):
                    end = text.find("*/", index + 2)
                    if end < 0:
                        raise ValueError("unclosed comment")
                    index = end + 2
                    parts[-1].append(" ")
                elif text.startswith("```", index):
                    raise ValueError("Markdown wrapper")
                elif text[index] in "'\"`[":
                    closing = "]" if text[index] == "[" else text[index]
                    index += 1
                    while index < len(text):
                        if text[index] == "\\":
                            index += 2
                        elif text[index] == closing:
                            if index + 1 < len(text) and text[index + 1] == closing:
                                index += 2
                            else:
                                index += 1
                                break
                        else:
                            index += 1
                    else:
                        raise ValueError("unclosed quoted data")
                    parts[-1].append(" ")
                elif text[index] == "$" and (match := re.match(r"\$(?:[A-Za-z_][A-Za-z_0-9]*)?\$", text[index:])):
                    marker = match.group()
                    end = text.find(marker, index + len(marker))
                    if end < 0:
                        raise ValueError("unclosed dollar quote")
                    index = end + len(marker)
                    parts[-1].append(" ")
                elif text[index] == ";":
                    parts.append([])
                    index += 1
                else:
                    parts[-1].append(text[index])
                    index += 1
            statements = [statement for part in parts if (statement := "".join(part).strip())]
            if not statements or any(not re.match(
                r"(?i)^(SELECT|WITH|INSERT|UPDATE|DELETE|REPLACE|CREATE|ALTER|DROP|TRUNCATE|"
                r"VALUES|EXPLAIN|PRAGMA|BEGIN|COMMIT|ROLLBACK|SAVEPOINT|RELEASE|END|"
                r"GRANT|REVOKE|MERGE|CALL|DO|SET|SHOW|USE|DESCRIBE|VACUUM|ANALYZE)\b", part
            ) for part in statements):
                raise ValueError("SQL wrapper")
    except (ValueError, SyntaxError, RecursionError):
        return {"json": "Нужен строгий JSON без Markdown, повторных ключей и NaN/Infinity.",
                "python": "Нужен синтаксически корректный Python-код без пояснений; допустим один блок ```python.",
                "sql": "Нужен SQL без Markdown и поясняющей обёртки; строки и комментарии должны быть закрыты."}[output_format]
    return ""


def _valid_reply(reply: object, *, phase: str = "propose") -> bool:
    return (isinstance(reply, Reply) and isinstance(reply.status, str)
            and reply.status in {"answer", "refused", "needs_clarification"}
            and _text(reply.text, 800 if phase == "review" else 16000)
            and isinstance(reply.steps, tuple) and len(reply.steps) <= 2
            and all(_text(step, 600) for step in reply.steps)
            and isinstance(reply.reason, str) and reply.reason in {"", "ambiguous", "policy", "missing_context"}
            and isinstance(reply.issues, tuple) and len(reply.issues) <= 3
            and all(_text(issue, 320) for issue in reply.issues)
            and _valid_checks(reply.checks, allow_replays=True) and all(item.kind not in {"file", "references"} for item in reply.checks))


async def run(request: Request, call: Callable[[Turn], Awaitable[Reply]], *,
              check: Callable[[Request, Candidate, tuple[Check, ...]], Awaitable[tuple[Evidence, ...]]] | None = None,
              max_calls: int = 8, timeout: float = 600) -> Result:
    """Independent proposals, mutual review, at most one repair/re-review round.

    A dispatch consumes budget before awaiting it. No adapter retries are allowed.
    Cancellation propagates; consent and the original goal cannot change mid-run.
    """
    if not (isinstance(request, Request) and isinstance(request.goal, str) and request.goal.strip()
            and isinstance(request.context, str)
            and isinstance(request.constraints, tuple) and len(request.constraints) <= 8
            and all(isinstance(item, str) and item.strip() for item in request.constraints)
            and type(request.allow_external) is bool and _text(request.task_id, 200, empty=True)
            and type(request.revision) is int and request.revision >= 0
            and isinstance(request.output_format, str) and request.output_format in {"text", "json", "python", "sql"}
            and isinstance(request.participation, str) and request.participation in {"joint", "local", "peer"}
            and _valid_checks(request.checks)
            and type(request.calls_used) is int and 0 <= request.calls_used <= 8
            and (request.deadline is None or (type(request.deadline) in (int, float)
                 and math.isfinite(request.deadline)))):
        raise ValueError("Некорректный запрос совместной работы")
    if sum(len(item.encode("utf-8")) for item in (request.goal, request.context, *request.constraints)) > 12000:
        raise ValueError("Цель, контекст и ограничения превышают общий предел 12000 UTF-8 bytes")
    if type(max_calls) is not int or not 1 <= max_calls <= 8:
        raise ValueError("Лимит вызовов должен быть целым числом от 1 до 8")
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 600:
        raise ValueError("Лимит времени должен быть больше 0 и не больше 600")
    if not callable(call) or (check is not None and not callable(check)):
        raise ValueError("Требуется функция вызова")
    loop = asyncio.get_running_loop()
    deadline = min(loop.time() + timeout, request.deadline) if request.deadline is not None else loop.time() + timeout
    events: list[Event] = []
    calls = request.calls_used
    actions = 0
    candidates: dict[str, Candidate] = {}
    evidence: dict[str, tuple[Evidence, ...]] = {}
    # Keep audit history separate from the current evidence used for selection.
    evidence_journal: list[Evidence] = []
    candidate_checks: dict[str, tuple[Check, ...]] = {}
    issues: dict[str, tuple[str, ...]] = {}
    author_issues: dict[str, tuple[str, ...]] = {}
    format_issues: dict[str, tuple[str, ...]] = {}
    actors = ("local", "peer") if request.participation == "joint" else (request.participation,)

    def inspect_format(actor: str) -> None:
        candidate = candidates[actor]
        problem = _format_issue(candidate.text, request.output_format)
        format_issues[actor] = (problem,) if problem else ()
        issues[actor] = author_issues.get(actor, ()) + format_issues[actor]
        if problem:
            events.append(Event(actor, "format", "invalid_format", problem,
                                candidate=candidate, issues=(problem,)))

    def remaining() -> float:
        value = deadline - loop.time()
        if value <= 0:
            raise _Stopped("failed", "timeout")
        return value


    def result(status: str, answer: str, reason: str = "", *,
               disagreements: tuple[str, ...] | None = None) -> Result:
        unresolved = tuple(dict.fromkeys(issue for values in issues.values() for issue in values))
        return Result(status, answer, tuple(events), calls, reason,
                      tuple(evidence_journal),
                      unresolved if disagreements is None else disagreements, request.participation)

    if "peer" in actors and not request.allow_external:
        return result("blocked", "Передача задачи внешней модели не разрешена.", "consent_required")

    async def dispatch(actor: str, phase: str, candidate: Candidate | None = None) -> Reply:
        nonlocal calls
        seconds = remaining()
        if calls >= max_calls:
            raise _Stopped("failed", "budget")
        calls += 1
        turn = Turn(actor, phase, request,
                    history=() if phase == "propose" else tuple(events), candidate=candidate,
                    evidence=() if candidate is None else tuple(evidence_journal),
                    checks=() if candidate is None else candidate_checks.get(candidate.actor, request.checks))
        try:
            reply = await asyncio.wait_for(call(turn), seconds)
        except asyncio.TimeoutError:
            raise _Stopped("failed", "timeout") from None
        except ProviderFailure as error:
            raise _Stopped("failed", error.reason) from None
        except Exception:
            raise _Stopped("failed", "provider_error") from None
        remaining()
        if not _valid_reply(reply, phase=phase):
            raise _Stopped("failed", "provider_response")
        events.append(Event(actor, phase, reply.status, reply.text, reason=reply.reason,
                            candidate=candidate, issues=reply.issues, checks=reply.checks))
        return reply

    async def invoke(actor: str, phase: str, candidate: Candidate | None = None) -> Reply:
        reply = await dispatch(actor, phase, candidate)
        if reply.status != "answer":
            problem = _format_issue(reply.text, "json") if request.output_format == "json" else ""
            if problem:
                terminal = Candidate(f"{actor}:terminal", actor, 0, reply.text)
                instruction = (f"{problem} Сохрани исходные status={reply.status} и reason={reply.reason!r} "
                               "в точности и смысл исходного ответа; измени только представление.")
                events.append(Event(actor, "format", "invalid_format", instruction,
                                    candidate=terminal, issues=(instruction,)))
                corrected = await dispatch(actor, "revise", terminal)
                if (corrected.status, corrected.reason) != (reply.status, reply.reason):
                    raise _Stopped("failed", "provider_response")
                problem = _format_issue(corrected.text, "json")
                if problem:
                    events.append(Event(actor, "format", "invalid_format", problem,
                                        candidate=replace(terminal, revision=1, text=corrected.text), issues=(problem,)))
                    raise _Stopped("failed", "invalid_output_format")
                reply = corrected
            raise _Stopped(reply.status, reply.reason, reply.text)
        return reply

    def checks_for(reply: Reply, existing: tuple[Check, ...], *, reviewer: str = "",
                   candidate: Candidate | None = None) -> tuple[Check, ...]:
        combined = {item.id: item for item in existing}
        updates = []
        for proposed in reply.checks:
            item = replace(proposed, origin="model")
            previous = combined.get(item.id)
            if previous is not None:
                # Echoes never confer the model's claimed trust or consume a run.
                if replace(item, origin=previous.origin).fingerprint == previous.fingerprint:
                    continue
                if previous.origin != "model" or candidate is None or reviewer == candidate.actor or not reviewer:
                    raise _Stopped("failed", "provider_response")
                updates.append(Event(reviewer, "check-update", "updated",
                                     f"{item.id}: {previous.fingerprint} -> {item.fingerprint}",
                                     candidate=candidate, checks=(previous, item)))
            combined[item.id] = item
        if len(combined) > 6:
            raise _Stopped("failed", "check_budget")
        events.extend(updates)
        return tuple(combined.values())

    async def verify(actor: str) -> None:
        nonlocal actions
        candidate = candidates[actor]
        if format_issues.get(actor):
            evidence[actor] = ()
            return
        required = {(item.id, item.fingerprint) for item in candidate_checks[actor]}
        cached = {(item.check_id, item.check_sha256): item for item in evidence.get(actor, ())
                  if item.artifact_sha256 == candidate.sha256 and (item.check_id, item.check_sha256) in required}
        specs = tuple(item for item in candidate_checks[actor] if (item.id, item.fingerprint) not in cached)
        evidence[actor] = tuple(cached.values())
        if not specs or check is None:
            return
        if actions + len(specs) > 6:
            raise _Stopped("blocked", "check_budget")
        actions += len(specs)
        expected = {item.id: (item.origin, item.fingerprint) for item in specs}
        try:
            receipts = await asyncio.wait_for(check(request, candidate, specs), remaining())
        except asyncio.TimeoutError:
            raise _Stopped("failed", "timeout") from None
        except Exception:
            raise _Stopped("failed", "check_error") from None
        remaining()
        if not isinstance(receipts, tuple) or len(receipts) != len(expected):
            raise _Stopped("failed", "invalid_evidence")
        seen = set()
        for item in receipts:
            if not (isinstance(item, Evidence) and isinstance(item.check_id, str)
                    and item.check_id in expected and item.check_id not in seen
                    and item.artifact_sha256 == candidate.sha256 and item.origin == expected[item.check_id][0]
                    and item.check_sha256 == expected[item.check_id][1]
                    and isinstance(item.status, str)
                    and item.status in {"passed", "failed", "blocked", "error", "cancelled"}
                    and _text(item.output, 24000, empty=True) and _text(item.reason, 1000, empty=True)):
                raise _Stopped("failed", "invalid_evidence")
            seen.add(item.check_id)
        if any(item.fingerprint != expected[item.id][1] for item in specs):
            raise _Stopped("failed", "invalid_evidence")
        evidence_journal.extend(receipts)
        evidence[actor] = tuple(cached.values()) + receipts
        if any(item.status == "cancelled" for item in receipts):
            raise _Stopped("cancelled", "check_cancelled")

    async def review(reviewer: str, target: str) -> None:
        reply = await invoke(reviewer, "review", candidates[target])
        issues[target] = tuple(dict.fromkeys(author_issues.get(target, ()) + format_issues.get(target, ()) + reply.issues))
        if reply.checks:
            candidate_checks[target] = checks_for(reply, candidate_checks[target],
                                                  reviewer=reviewer, candidate=candidates[target])
            await verify(target)

    def eligible(actor: str, blocked_artifacts: set[str]) -> bool:
        digest = candidates[actor].sha256
        observed = {(item.check_id, item.check_sha256) for item in evidence.get(actor, ())
                    if item.artifact_sha256 == digest}
        required = {(item.id, item.fingerprint) for item in candidate_checks[actor]}
        return not issues.get(actor) and required <= observed and digest not in blocked_artifacts

    def verified(actor: str) -> bool:
        if any(item.kind == "python" and item.origin in {"user", "independent"} for item in request.checks):
            return False
        required = {(item.id, item.fingerprint) for item in request.checks if item.origin in {"user", "independent"}}
        behavioral = any(item.kind in {"numbers", "sql"} and item.origin in {"user", "independent"}
                         for item in request.checks)
        observed = {(item.check_id, item.check_sha256) for item in evidence.get(actor, ())
                    if item.artifact_sha256 == candidates[actor].sha256
                    and item.status == "passed" and item.origin in {"user", "independent"}}
        return behavioral and bool(required) and required <= observed and not issues.get(actor) and all(
            item.status == "passed" for item in evidence.get(actor, ()))

    try:
        for actor in actors:
            reply = await invoke(actor, "propose")
            candidates[actor] = Candidate(actor, actor, 0, reply.text)
            candidate_checks[actor] = checks_for(reply, request.checks)
            author_issues[actor] = issues[actor] = reply.issues
            inspect_format(actor)
        for actor in actors:
            await verify(actor)
        if len(actors) == 2:
            await review("local", "peer")
            await review("peer", "local")
        repair = [actor for actor in actors if issues.get(actor) or any(
            item.status == "failed" for item in evidence.get(actor, ()))]
        for actor in repair:
            previous = candidates[actor]
            reply = await invoke(actor, "revise", previous)
            candidates[actor] = Candidate(previous.id, actor, previous.revision + 1, reply.text)
            author_issues[actor] = issues[actor] = reply.issues
            inspect_format(actor)
            candidate_checks[actor] = checks_for(reply, candidate_checks[actor])
            evidence[actor] = ()
            await verify(actor)
        if len(actors) == 2:
            for target in repair:
                await review("peer" if target == "local" else "local", target)
        if any(issues.values()):
            return result("disagreement" if len(actors) == 2 else "needs_clarification",
                          "Остались неподтверждённые возражения; решение не принято.",
                          "invalid_output_format" if any(format_issues.values()) else "unresolved_issues")
        # A definition stays active while any candidate retains it, even when
        # another author's check with the same id has already been corrected.
        active_versions = {(item.id, item.fingerprint) for checks in candidate_checks.values() for item in checks}
        blocked_artifacts = {item.artifact_sha256 for item in evidence_journal
                             if item.status != "passed" and (item.check_id, item.check_sha256) in active_versions}
        admissible = [candidate for actor, candidate in candidates.items() if eligible(actor, blocked_artifacts)]
        passing = [candidate for candidate in admissible if verified(candidate.actor)]
        if passing:
            selected = min(passing, key=lambda item: item.sha256)
            return result("verified", selected.text)
        if not admissible:
            return result("blocked", "Проверки не подтвердили ни одного кандидата.", "checks_incomplete")
        # Eligibility already requires passing current receipts. Prefer an
        # observed behavioral check to none, without treating it as proof.
        selected = min(admissible, key=lambda item: (
            not any(spec.kind in {"numbers", "sql", "python"} for spec in candidate_checks[item.actor]),
            item.sha256,
        ))
        distinct = len({item.text for item in admissible}) > 1
        return result("unverified", selected.text,
                      "unverified_alternatives" if distinct else "no_independent_evidence")
    except _Stopped as stopped:
        return result(stopped.status, stopped.answer or "Не удалось завершить совместную работу.", stopped.reason)
