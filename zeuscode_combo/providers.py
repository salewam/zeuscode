from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
from math import isfinite
from typing import Any, Literal

import httpx

from .config import Settings
from .contracts import ProviderError

Provider = Literal["qwen", "deepseek"]
USAGE_FIELDS = ("prompt_tokens", "completion_tokens", "total_tokens")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _invalid_constant(_: str) -> Any:
    raise ValueError("non-finite JSON number")


def _finite_float(number: str) -> float:
    value = float(number)
    if not isfinite(value):
        raise ValueError("JSON number out of range")
    return value


def strict_json(text: str | bytes) -> Any:
    # Python's default decoder accepts NaN and duplicate object keys.
    return json.loads(text, object_pairs_hook=_unique_object, parse_constant=_invalid_constant,
                      parse_float=_finite_float)


def _usage(data: Any) -> dict[str, int | None]:
    raw = data if isinstance(data, dict) else {}
    return {key: value if type(value := raw.get(key)) is int and value >= 0 else None
            for key in USAGE_FIELDS}


@dataclass(frozen=True)
class ProviderReply:
    message: dict[str, Any]
    finish_reason: str
    usage: dict[str, int | None]


class ProviderReplyError(ProviderError):
    def __init__(self, message: str, *, code: str, usage: dict[str, int | None]):
        super().__init__(message, code=code)
        self.usage = usage


def _chat_url(base_url: str) -> str:
    base = base_url.rstrip("/")
    return base + ("" if base.endswith("/v1") else "/v1") + "/chat/completions"


class ChatProviders:
    """One OpenAI-compatible HTTP boundary; no hidden retries or failover."""

    def __init__(self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None):
        self.settings = settings
        self._client = httpx.AsyncClient(
            transport=transport, timeout=settings.stage_timeout_seconds, trust_env=False,
        )

    def model(self, provider: Provider) -> str:
        return self.settings.qwen_model if provider == "qwen" else self.settings.deepseek_model

    def require_deepseek_key(self) -> str:
        try:
            key = self.settings.deepseek_key()
        except (OSError, UnicodeError):
            raise ProviderError("DeepSeek key is unreadable", code="missing_deepseek_key", status=503) from None
        if not key:
            raise ProviderError("DeepSeek key is not installed", code="missing_deepseek_key", status=503)
        return key

    async def _post(self, url: str, body: dict[str, Any], headers: dict[str, str] | None = None) -> httpx.Response:
        async with asyncio.timeout(self.settings.stage_timeout_seconds):
            return await self._client.post(url, json=body, headers=headers)

    async def count_input_tokens(self, payload: dict[str, Any]) -> int:
        """Count the Qwen input template, without generating a completion."""
        body = {**payload, "model": self.settings.qwen_model, "stream": False}
        endpoint = _chat_url(self.settings.qwen_url) + "/input_tokens"
        code = "input_token_count_failed"
        try:
            response = await self._post(endpoint, body)
        except (TimeoutError, httpx.TimeoutException):
            raise ProviderError("Qwen input token counter timed out", code=code, status=504) from None
        except (httpx.RequestError, httpx.InvalidURL):
            raise ProviderError("Qwen input token counter transport failed", code=code) from None
        if not response.is_success:
            raise ProviderError(f"Qwen input token counter returned HTTP {response.status_code}", code=code)
        try:
            data = strict_json(response.content)
        except (ValueError, RecursionError):
            data = None
        count = data.get("input_tokens") if isinstance(data, dict) else None
        if type(count) is not int or count < 0:
            raise ProviderError("Qwen input token counter returned an invalid count", code=code)
        return count

    async def complete(
        self, provider: Provider, payload: dict[str, Any], *, deepseek_key: str,
    ) -> ProviderReply:
        body = {**payload, "model": self.model(provider), "stream": False}
        headers = {}
        url = self.settings.qwen_url
        if provider == "deepseek":
            url = self.settings.deepseek_url
            headers["Authorization"] = f"Bearer {deepseek_key}"
            # The SDK extra_body fields are merged into the root JSON on the wire.
            body["thinking"] = {"type": "disabled"}
            # Stable Chat Completions does not document parallel_tool_calls;
            # the engine prompts for and enforces the caller's limit locally.
            body.pop("parallel_tool_calls", None)
            # DeepSeek's native strict tool mode requires /beta and restricts
            # schemas. Strip only that transport flag, not any schema content.
            tools = body.get("tools")
            if tools and any("strict" in tool["function"] for tool in tools):
                body["tools"] = [
                    {**tool, "function": {key: value for key, value in tool["function"].items() if key != "strict"}}
                    for tool in tools
                ]
            if (body.get("response_format") or {}).get("type") == "json_schema":
                # DeepSeek supports json_object, not OpenAI's json_schema mode.
                # The engine includes the full schema in the instruction and validates locally.
                schema = body["response_format"]["json_schema"]["schema"]
                output_type = "json_object" if isinstance(schema, dict) and schema.get("type") == "object" else "text"
                body["response_format"] = {"type": output_type}

        try:
            response = await self._post(_chat_url(url), body, headers)
        except (TimeoutError, httpx.TimeoutException):
            raise ProviderError(f"{provider} timed out", code="provider_timeout", status=504) from None
        except (httpx.RequestError, httpx.InvalidURL):
            raise ProviderError(f"{provider} transport failed", code="provider_transport_error") from None

        if not response.is_success:
            status = response.status_code
            if status == 429:
                code = "provider_rate_limit"
            elif status in (401, 403):
                code = "provider_auth_error"
            else:
                code = "provider_http_error"
            # HTTP error bodies can include private request data.
            raise ProviderError(f"{provider} returned HTTP {status}", code=code)
        try:
            data = strict_json(response.content)
        except (ValueError, RecursionError):
            data = None
        usage = _usage(data.get("usage") if isinstance(data, dict) else None)
        choices = data.get("choices") if isinstance(data, dict) else None
        if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
            raise ProviderReplyError(f"{provider} returned invalid choices", code="provider_protocol_error", usage=usage)

        choice = choices[0]
        finish = choice.get("finish_reason")
        if finish == "length":
            raise ProviderReplyError(f"{provider} response was truncated", code="truncation", usage=usage)
        message = choice.get("message")
        if finish == "content_filter" or (isinstance(message, dict) and message.get("refusal")):
            raise ProviderReplyError(f"{provider} refused the request", code="provider_refusal", usage=usage)
        if finish not in ("stop", "tool_calls") or not isinstance(message, dict):
            raise ProviderReplyError(f"{provider} returned an invalid completion", code="provider_protocol_error", usage=usage)

        # Keep a closed public message shape; in particular, never forward reasoning_content.
        public = {key: message[key] for key in ("role", "content", "tool_calls") if key in message}
        return ProviderReply(public, finish, usage)

    async def aclose(self) -> None:
        await self._client.aclose()
