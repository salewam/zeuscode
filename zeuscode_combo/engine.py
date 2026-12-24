from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from importlib.resources import files
from inspect import isawaitable
import json
from typing import Any

import httpx
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from jsonschema.validators import validator_for
from pydantic import BaseModel, ConfigDict, ValidationError
from referencing import Registry
from referencing.exceptions import Unresolvable

from .config import Settings
from .contracts import ComboError, ComboResult, Critique, Evidence, Finding
from .memory import MemoryStore
from .providers import ChatProviders, Provider, ProviderReply, ProviderReplyError, USAGE_FIELDS, strict_json

_AUTHORS: tuple[Provider, ...] = ("qwen", "deepseek")
_PEER: dict[Provider, Provider] = {"qwen": "deepseek", "deepseek": "qwen"}
_SAMPLING_FIELDS = ("temperature", "top_p", "presence_penalty", "frequency_penalty", "stop", "seed")


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), allow_nan=False)


def _bad_request(message: str) -> ComboError:
    return ComboError(message, code="invalid_request", status=400)


def _validator(schema: Any) -> Any:
    if not isinstance(schema, (dict, bool)):
        raise _bad_request("Expected a JSON Schema")
    try:
        cls = validator_for(schema, default=None)
        if not isinstance(schema, dict) or "$schema" not in schema:
            cls = Draft202012Validator
        if cls is None:
            raise _bad_request("Unsupported JSON Schema dialect")
        cls.check_schema(schema)
        # Never allow an argument schema to fetch external resources during validation.
        return cls(schema, registry=Registry(), format_checker=cls.FORMAT_CHECKER)
    except (SchemaError, RecursionError, TypeError, ValueError):
        raise _bad_request("Invalid JSON Schema") from None


class _InvalidOutput(ValueError):
    def __init__(self, message: str, *, repairable: bool = False):
        super().__init__(message)
        self.repairable = repairable


def _json_object(text: Any, label: str) -> dict:
    try:
        value = strict_json(text) if isinstance(text, str) else None
    except (ValueError, RecursionError):
        value = None
    if not isinstance(value, dict):
        raise _InvalidOutput(f"{label} must be a strict JSON object", repairable=True)
    return value


def _check_schema(validator: Any, value: Any, label: str) -> None:
    try:
        problem = next(validator.iter_errors(value), None)
    except (Unresolvable, RecursionError, ValueError, TypeError, LookupError):
        raise _InvalidOutput(f"{label} schema could not be evaluated") from None
    if problem is not None:
        raise _InvalidOutput(f"{label} violates its JSON schema ({problem.validator})", repairable=True)


@dataclass(frozen=True)
class _Conversation:
    base: dict[str, Any]
    tools: dict[str, Any]
    tool_choice: str
    forced_tool: str | None
    parallel_tools: bool
    response_type: str
    response_validator: Any
    output_limit: int

    @classmethod
    def parse(cls, request: dict, settings: Settings) -> _Conversation:
        messages = request.get("messages")
        if not isinstance(messages, list) or not messages or not all(
            isinstance(message, dict) and isinstance(message.get("role"), str) for message in messages
        ):
            raise _bad_request("messages must be a non-empty array of message objects")
        # Preserve the full conversation verbatim except private reasoning fields.
        history = [{key: value for key, value in message.items() if key != "reasoning_content"}
                   for message in messages]
        if type(request.get("n", 1)) is not int or request.get("n", 1) != 1:
            raise _bad_request("Only one choice per completion is supported")
        base = {key: request[key] for key in _SAMPLING_FIELDS if key in request}
        base["messages"] = history

        raw_tools = request.get("tools")
        if raw_tools is not None and not isinstance(raw_tools, list):
            raise _bad_request("tools must be an array")
        tools = {}
        for tool in raw_tools or []:
            if not isinstance(tool, dict) or tool.get("type") != "function" or not isinstance(tool.get("function"), dict):
                raise _bad_request("Only function tools are supported")
            function = tool["function"]
            name = function.get("name")
            if not isinstance(name, str) or not name or name in tools:
                raise _bad_request("Tools need unique function names")
            parameters = function.get("parameters")
            tools[name] = _validator(parameters if parameters is not None else {"maxProperties": 0})
        if "tools" in request:
            base["tools"] = raw_tools

        forced = None
        tool_choice = request.get("tool_choice")
        if tool_choice is not None:
            base["tool_choice"] = tool_choice
        if isinstance(tool_choice, dict):
            function = tool_choice.get("function")
            forced = function.get("name") if isinstance(function, dict) else None
            if tool_choice.get("type") != "function" or not isinstance(forced, str) or forced not in tools:
                raise _bad_request("tool_choice must name a declared function")
            choice = "required"
        elif tool_choice is None:
            choice = "auto" if tools else "none"
        elif tool_choice in ("auto", "none", "required"):
            choice = tool_choice
        else:
            raise _bad_request("Invalid tool_choice")
        if choice == "required" and not tools:
            raise _bad_request("Required tool_choice needs at least one tool")
        parallel = request.get("parallel_tool_calls", True)
        if not isinstance(parallel, bool):
            raise _bad_request("parallel_tool_calls must be a boolean")
        if "parallel_tool_calls" in request:
            base["parallel_tool_calls"] = parallel

        response_type = "text"
        response_validator = None
        response_format = request.get("response_format")
        if response_format is not None:
            if not isinstance(response_format, dict) or response_format.get("type") not in (
                "text", "json_object", "json_schema",
            ):
                raise _bad_request("Unsupported response_format")
            response_type = response_format["type"]
            if response_type == "json_schema":
                wrapper = response_format.get("json_schema")
                if not isinstance(wrapper, dict) or "schema" not in wrapper:
                    raise _bad_request("response_format.json_schema must include a schema")
                response_validator = _validator(wrapper["schema"])
            base["response_format"] = response_format

        output_limit = settings.max_draft_tokens
        for key in ("max_tokens", "max_completion_tokens"):
            cap = request.get(key)
            if cap is not None:
                if type(cap) is not int or cap <= 0:
                    raise _bad_request(f"{key} must be a positive integer")
                output_limit = min(output_limit, cap)
        return cls(base, tools, choice, forced, parallel, response_type, response_validator, output_limit)

    def candidate(self, reply: ProviderReply) -> _Candidate:
        message = reply.message
        content = message.get("content")
        if message.get("role") != "assistant" or (content is not None and not isinstance(content, str)):
            raise _InvalidOutput("Expected an assistant message with text or null content")
        raw_calls = message.get("tool_calls")
        if raw_calls is None:
            raw_calls = []
        if not isinstance(raw_calls, list):
            raise _InvalidOutput("tool_calls must be an array")
        if bool(raw_calls) != (reply.finish_reason == "tool_calls"):
            raise _InvalidOutput("Tool calls disagree with the finish reason")
        if (raw_calls and self.tool_choice == "none") or (not raw_calls and self.tool_choice == "required"):
            raise _InvalidOutput("Assistant did not follow tool_choice")
        if not self.parallel_tools and len(raw_calls) > 1:
            raise _InvalidOutput("Multiple tool calls are not allowed")

        public = {"role": "assistant", "content": content}
        calls = []
        ids = set()
        for call in raw_calls:
            if not isinstance(call, dict) or call.get("type") != "function":
                raise _InvalidOutput("Expected function tool calls")
            identifier, function = call.get("id"), call.get("function")
            if not isinstance(identifier, str) or not identifier.strip() or identifier in ids or not isinstance(function, dict):
                raise _InvalidOutput("Tool calls need unique non-empty IDs and function objects")
            ids.add(identifier)
            name, arguments = function.get("name"), function.get("arguments")
            if not isinstance(name, str) or name not in self.tools or (self.forced_tool and name != self.forced_tool):
                raise _InvalidOutput("Assistant called an undeclared or non-selected function")
            value = _json_object(arguments, "Tool arguments")
            _check_schema(self.tools[name], value, "Tool arguments")
            calls.append({"id": identifier, "type": "function", "function": {"name": name, "arguments": arguments}})
        if calls:
            public["tool_calls"] = calls

        if self.response_type != "text" and (not calls or (content and content.strip())):
            if self.response_type == "json_object":
                _json_object(content, "Assistant content")
            else:
                try:
                    if content is None:
                        raise ValueError
                    value = strict_json(content)
                except (ValueError, RecursionError):
                    raise _InvalidOutput("Assistant content is not strict JSON", repairable=True) from None
                _check_schema(self.response_validator, value, "Assistant content")
        elif not calls and (not content or not content.strip()):
            raise _InvalidOutput("Empty assistant response")
        return _Candidate(public, reply.finish_reason, reply.usage)


@dataclass(frozen=True)
class _Candidate:
    message: dict
    finish_reason: str
    usage: dict[str, int | None]

    def selection_key(self, structured_content: bool) -> tuple:
        calls = self.message.get("tool_calls", [])
        content = self.message["content"]
        if calls and content == "":
            content = None  # Two representations of an absent tool-call preamble.
        if structured_content and content is not None and content.strip():
            content = _comparable_json(content)
        actions = tuple((call["function"]["name"], _comparable_json(call["function"]["arguments"]))
                        for call in calls)
        return self.finish_reason, content, actions


def _comparable_json(text: str) -> Any:
    # Already validated. Compare JSON structurally, with exact numbers tagged
    # to avoid Python conflating true/false with 1/0. Keep tool order significant.
    def number(token: str) -> tuple[Decimal]:
        return (Decimal(token),)

    try:
        return json.loads(text, parse_int=number, parse_float=number)
    except InvalidOperation:
        # If an exponent is outside Decimal's range, don't assume equivalence.
        return (text,)


def _text_parts(content: Any) -> list[str]:
    if isinstance(content, str):
        return [content]
    if isinstance(content, list):
        return [part["text"] for part in content if isinstance(part, dict)
                and part.get("type") == "text" and isinstance(part.get("text"), str)]
    return []


def _matches(evidence: Evidence, history: list[dict], candidate: _Candidate) -> bool:
    if not evidence.quote.strip():
        return False
    if evidence.source == "candidate":
        if evidence.index != 0:
            return False
        texts = _text_parts(candidate.message["content"])
        for call in candidate.message.get("tool_calls", []):
            texts.extend((call["function"]["name"], call["function"]["arguments"]))
    else:
        if evidence.index >= len(history):
            return False
        message = history[evidence.index]
        if (message["role"] == "tool") != (evidence.source == "tool_result"):
            return False
        texts = _text_parts(message.get("content"))
    return any(evidence.quote in text for text in texts)


@dataclass(frozen=True)
class _Review:
    verdict: str
    grounded: list[Finding]
    unsupported: int

    @property
    def must_fix(self) -> bool:
        return any(finding.severity == "must_fix" for finding in self.grounded)

    @property
    def accepted(self) -> bool:
        return self.verdict == "accept" and not self.must_fix


def _review(reply: ProviderReply, history: list[dict], candidate: _Candidate) -> _Review:
    if reply.message.get("role") != "assistant" or reply.message.get("tool_calls") not in (None, []) or reply.finish_reason != "stop":
        raise _InvalidOutput("A critic must return assistant JSON without tool calls")
    data = _json_object(reply.message.get("content"), "Critique")
    try:
        critique = Critique.model_validate(data, strict=True)
    except ValidationError as exc:
        # Never put model text or unknown field names in diagnostics.
        kind = exc.errors(include_url=False, include_context=False, include_input=False)[0]["type"]
        raise _InvalidOutput(f"Critique violates its schema ({kind})", repairable=True) from None
    grounded = [finding for finding in critique.findings if _matches(finding.evidence, history, candidate)]
    return _Review(critique.verdict, grounded, len(critique.findings) - len(grounded))


class _Selection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    selected: Provider


def _selection(reply: ProviderReply) -> _Selection:
    if reply.message.get("role") != "assistant" or reply.message.get("tool_calls") not in (None, []) or reply.finish_reason != "stop":
        raise _InvalidOutput("A selector must return assistant JSON without tool calls")
    data = _json_object(reply.message.get("content"), "Selection")
    try:
        return _Selection.model_validate(data)
    except ValidationError:
        raise _InvalidOutput("Selection must contain only selected: qwen or deepseek", repairable=True) from None


@dataclass
class _Budget:
    max_calls: int
    max_tokens: int
    calls: int = 0
    spent: int = 0
    in_flight: int = 0
    repaired: bool = False
    usage: dict[str, int | None] = field(default_factory=lambda: dict.fromkeys(USAGE_FIELDS, 0))

    def reserve(self, caps: list[int]) -> None:
        if self.calls + len(caps) > self.max_calls:
            raise ComboError("Model call budget exhausted", code="call_budget")
        if self.spent + self.in_flight + sum(caps) > self.max_tokens:
            raise ComboError("Generated token budget exhausted", code="token_budget")
        self.calls += len(caps)
        self.in_flight += sum(caps)

    def complete(self, cap: int, usage: dict[str, int | None]) -> None:
        self.in_flight -= cap
        observed = usage["completion_tokens"]
        # Unknown usage spends the full reservation but remains unknown in telemetry.
        self.spent += cap if observed is None else observed
        for key in USAGE_FIELDS:
            total, delta = self.usage[key], usage[key]
            self.usage[key] = None if total is None or delta is None else total + delta


_Output = _Candidate | _Review | _Selection | _InvalidOutput


@dataclass(frozen=True)
class _Job:
    provider: Provider
    stage: str
    cap: int
    instruction: str
    parse: Callable[[ProviderReply], _Output]
    review_round: int | None = None
    repair_error: str | None = None


class ComboEngine:
    def __init__(self, settings: Settings, memory: MemoryStore, transport: httpx.AsyncBaseTransport | None = None):
        self.settings = settings
        self.memory = memory
        self.providers = ChatProviders(settings, transport)
        prompts = files("zeuscode_combo").joinpath("prompts")
        artifacts = {name: prompts.joinpath(f"{name}.txt").read_bytes()
                     for name in ("draft", "critique", "revision", "selection", "repair")}
        self.prompts = {name: raw.decode("utf-8").strip() for name, raw in artifacts.items()}
        self.prompt_sha256 = {name: sha256(raw).hexdigest() for name, raw in artifacts.items()}

    async def aclose(self) -> None:
        await self.providers.aclose()

    async def run_chat(self, request: dict, *, run_id: str, scope: str, progress=None) -> ComboResult:
        if not isinstance(request, dict):
            raise _bad_request("Chat request must be a JSON object")
        try:
            canonical = json.dumps(request, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
        except (ValueError, TypeError, RecursionError):
            raise _bad_request("Chat request must be valid JSON") from None
        self.memory.create_run(run_id, scope, sha256(canonical.encode()).hexdigest())
        budget = _Budget(self.settings.max_calls, self.settings.max_generated_tokens)
        workflow = _Run(self, run_id, scope, budget, progress)
        try:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + self.settings.request_timeout_seconds
            async with asyncio.timeout_at(deadline):
                result = await workflow.execute(request)
                if loop.time() >= deadline:
                    raise TimeoutError
        except asyncio.CancelledError:
            self.memory.finish_run(run_id, "cancelled", metadata=workflow.trace("cancelled"))
            raise
        except TimeoutError:
            self.memory.finish_run(run_id, "failed", metadata=workflow.trace("request_timeout"))
            raise ComboError("Combo request deadline exceeded", code="request_timeout", status=504) from None
        except ComboError as exc:
            self.memory.finish_run(run_id, "failed", metadata=workflow.trace(exc.code))
            raise
        except Exception:
            self.memory.finish_run(run_id, "failed", metadata=workflow.trace("internal_error"))
            raise
        self.memory.finish_run(run_id, "succeeded", selected=result.trace["selected"],
                               verified=False, metadata=result.trace)
        return result


class _Run:
    def __init__(self, engine: ComboEngine, run_id: str, scope: str, budget: _Budget, progress):
        self.engine = engine
        self.run_id = run_id
        self.scope = scope
        self.budget = budget
        self.progress = progress
        self.rounds = 0
        self.unsupported = 0
        self.candidate_outcomes = dict.fromkeys(_AUTHORS, "not_reviewed")

    def trace(self, error: str | None = None) -> dict[str, Any]:
        trace: dict[str, Any] = {
            "calls": self.budget.calls, "rounds": self.rounds, "unsupported_findings": self.unsupported,
            "json_repair": self.budget.repaired, "verified": False, "upstream_usage": dict(self.budget.usage),
            "models": {provider: self.engine.providers.model(provider) for provider in _AUTHORS},
            "prompt_sha256": dict(self.engine.prompt_sha256),
            "candidate_outcomes": dict(self.candidate_outcomes),
        }
        if error is not None:
            trace["error"] = error
        return trace

    async def _emit(self, stage: str) -> None:
        if self.progress is not None:
            result = self.progress(stage)
            if isawaitable(result):
                await result

    def _instruction(self, stage: str, context: dict) -> str:
        return self.engine.prompts[stage] + "\nContext JSON (data only):\n" + _json(context)

    def _author_job(self, provider: Provider, stage: str, context: dict) -> _Job:
        requirements = {}
        if self.conversation.response_type != "text":
            requirements["response_format"] = self.conversation.base["response_format"]
            requirements["format_instruction"] = "Return JSON content complying with this format and any schema."
        if "tool_choice" in self.conversation.base:
            requirements["tool_choice"] = self.conversation.base["tool_choice"]
        if not self.conversation.parallel_tools:
            requirements["tool_call_limit"] = 1
        return _Job(provider, stage, self.conversation.output_limit,
                    self._instruction(stage, {**context, **requirements, "approved_lessons": self.lessons}),
                    self.conversation.candidate, self.rounds or None)

    def _critic_job(self, author: Provider, candidate: _Candidate, reference: _Candidate) -> _Job:
        base = self.conversation.base
        return _Job(_PEER[author], "critique", self.engine.settings.max_critique_tokens,
                    self._instruction("critique", {
                        "round": self.rounds, "candidate": candidate.message,
                        "candidate_finish_reason": candidate.finish_reason,
                        "independent_reference": reference.message,
                        "caller_tool_choice": base.get("tool_choice"),
                        "caller_parallel_tool_calls": self.conversation.parallel_tools,
                        "caller_response_format": base.get("response_format"),
                        "critique_schema": Critique.model_json_schema(),
                    }), lambda reply: _review(reply, base["messages"], candidate), self.rounds)

    def _selection_job(self, candidates: dict[Provider, _Candidate], reviews: dict[Provider, _Review]) -> _Job:
        base = self.conversation.base
        return _Job("deepseek", "selection", min(128, self.engine.settings.max_critique_tokens),
                    self._instruction("selection", {
                        "candidates": {author: {
                            "message": candidates[author].message,
                            "finish_reason": candidates[author].finish_reason,
                            "peer_review": {
                                "verdict": reviews[author].verdict,
                                "findings": [finding.model_dump() for finding in reviews[author].grounded],
                                "unsupported_findings_omitted": reviews[author].unsupported,
                            },
                        } for author in _AUTHORS},
                        "caller_tool_choice": base.get("tool_choice"),
                        "caller_parallel_tool_calls": self.conversation.parallel_tools,
                        "caller_response_format": base.get("response_format"),
                        "selection_schema": _Selection.model_json_schema(),
                    }), _selection)

    async def _call(self, job: _Job, stage: str) -> _Output:
        base = self.conversation.base
        instruction = job.instruction
        if job.repair_error is not None:
            instruction += "\n" + self._instruction("repair", {"validation_error": job.repair_error})
        payload = {**base, "messages": [*base["messages"], {"role": "user", "content": instruction}],
                   "max_tokens": job.cap}
        if job.stage in ("critique", "selection"):
            payload.pop("stop", None)
            payload.update(tool_choice="none", response_format={"type": "json_object"})

        clock = asyncio.get_running_loop().time
        started = clock()
        usage: dict[str, int | None] = dict.fromkeys(USAGE_FIELDS)
        verdict = "error"
        detail: dict[str, Any] = {} if job.review_round is None else {"round": job.review_round}
        if stage == "repair":
            detail["stage"] = job.stage
        try:
            reply = await self.engine.providers.complete(job.provider, payload, deepseek_key=self.key)
            usage = reply.usage
            reported = usage["completion_tokens"]
            if reported is not None and reported > job.cap:
                raise ComboError("Provider exceeded its generated token reservation", code="token_budget")
            try:
                output = job.parse(reply)
            except _InvalidOutput as exc:
                verdict = "invalid"
                detail["repairable"] = exc.repairable
                return exc
            if isinstance(output, _Review):
                verdict = output.verdict
                self.unsupported += output.unsupported
                detail.update(grounded=len(output.grounded), unsupported=output.unsupported, must_fix=output.must_fix)
            else:
                verdict = "valid"
            return output
        except ProviderReplyError as exc:
            usage = exc.usage
            detail["error"] = exc.code
            raise
        except ComboError as exc:
            detail["error"] = exc.code
            raise
        except asyncio.CancelledError:
            verdict = "cancelled"
            raise
        finally:
            self.budget.complete(job.cap, usage)
            self.engine.memory.record_step(self.run_id, stage, self.engine.providers.model(job.provider), usage,
                                           int((clock() - started) * 1000), verdict, detail)

    async def _batch(self, jobs: list[_Job]) -> list[_Candidate | _Review | _Selection]:
        if not jobs:
            return []
        stage = jobs[0].stage
        await self._emit(stage)
        self.budget.reserve([job.cap for job in jobs])
        tasks = [asyncio.create_task(self._call(job, stage)) for job in jobs]
        try:
            results = await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        outputs = []
        for job, result in zip(jobs, results, strict=True):
            if isinstance(result, _InvalidOutput) and result.repairable and not self.budget.repaired:
                await self._emit("repair")
                self.budget.reserve([job.cap])
                self.budget.repaired = True
                result = await self._call(replace(job, repair_error=str(result)), "repair")
            if isinstance(result, _InvalidOutput):
                code = {"critique": "invalid_critique", "selection": "invalid_selection"}.get(stage, "invalid_assistant_output")
                raise ComboError(str(result), code=code)
            outputs.append(result)
        return outputs

    async def execute(self, request: dict) -> ComboResult:
        self.conversation = _Conversation.parse(request, self.engine.settings)
        self.key = self.engine.providers.require_deepseek_key()
        input_tokens = await self.engine.providers.count_input_tokens(self.conversation.base)
        self.lessons = [row["text"] for row in self.engine.memory.list_lessons(self.scope, limit=8)
                        if row.get("scope") == self.scope and row.get("status") == "approved"]
        drafts = await self._batch([self._author_job(author, "draft", {}) for author in _AUTHORS])
        independent_drafts = dict(zip(_AUTHORS, drafts, strict=True))
        candidates = independent_drafts.copy()
        accepted: dict[Provider, _Review] = {}
        revised_sources: dict[Provider, set[str]] = {}
        max_rounds = min(2, self.engine.settings.max_rounds)
        for self.rounds in range(1, max_rounds + 1):
            targets = [author for author in _AUTHORS if author not in accepted]
            reviews = await self._batch([
                self._critic_job(author, candidates[author], independent_drafts[_PEER[author]])
                for author in targets
            ])
            revising = []
            for author, review in zip(targets, reviews, strict=True):
                if review.accepted:
                    accepted[author] = review
                    self.candidate_outcomes[author] = "accepted"
                    continue
                if review.must_fix or self.candidate_outcomes[author] == "unresolved_must_fix":
                    self.candidate_outcomes[author] = "unresolved_must_fix"
                else:
                    self.candidate_outcomes[author] = "rejected" if review.verdict == "reject" else "not_accepted"
                if self.rounds < max_rounds and review.grounded:
                    revising.append((author, review.grounded))
            if len(accepted) == len(_AUTHORS):
                break
            revisions = await self._batch([self._author_job(author, "revision", {
                "round": self.rounds, "own_candidate": candidates[author].message,
                "findings": [finding.model_dump() for finding in findings],
            }) for author, findings in revising])
            for (author, findings), revision in zip(revising, revisions, strict=True):
                candidates[author] = revision
                revised_sources[author] = {finding.evidence.source for finding in findings if finding.severity == "must_fix"}

        if not accepted:
            if "unresolved_must_fix" in self.candidate_outcomes.values():
                raise ComboError("Grounded must-fix findings remain unresolved", code="unresolved_must_fix")
            raise ComboError("Neither candidate received peer acceptance", code="no_accepted_candidate")
        if len(accepted) == 1:
            winner = next(iter(accepted))
            selection_method = "single_accepted"
        else:
            structured = self.conversation.response_type != "text"
            if candidates["qwen"].selection_key(structured) == candidates["deepseek"].selection_key(structured):
                winner = "deepseek"
                selection_method = "equivalent"
            else:
                decision, = await self._batch([self._selection_job(candidates, accepted)])
                winner = decision.selected
                selection_method = "selector"
        selected = candidates[winner]
        trace = self.trace()
        trace.update(selected=self.engine.providers.model(winner), selected_provider=winner,
                     selection_method=selection_method)
        if sources := revised_sources.get(winner):
            # Persist a bounded process lesson, not model text, quotations, or prompts.
            self.engine.memory.propose_lesson(
                self.scope, self.run_id,
                "Verify material peer-review findings against the cited source before revising an answer.",
                f"Peer accepted a revision after matching citations from {', '.join(sorted(sources))}; no external test was run.",
            )
        completion_tokens = selected.usage["completion_tokens"]
        logical_usage = {
            "prompt_tokens": input_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": input_tokens + completion_tokens if completion_tokens is not None else None,
        }
        return ComboResult(selected.message, selected.finish_reason, logical_usage, trace)
