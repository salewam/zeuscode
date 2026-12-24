"""One real Hermes/Qwen proposal, isolated from files, tools and external network."""

import asyncio
import json
import math
from pathlib import Path
import sys
import tempfile
import threading


_TRANSPORT_STATE = threading.local()


async def plan(topic, key):
    from .team_recovery import ProviderFailure

    with tempfile.TemporaryDirectory(prefix="zeus-hermes-") as home:
        # Hermes reads these supported settings before building its system context.
        # The host toolchain probe is unrelated to the external verification stage.
        (Path(home) / "config.yaml").write_text(json.dumps({"agent": {
            "environment_probe": False,
            "environment_hint": (
                "This is a proposal-only process, not the user's execution environment. "
                "The host, home and scratch paths describe only this isolated process. "
                "An external coordinator runs checks after receiving the proposal; "
                "local tool availability is not evidence about that separate environment."
            ),
        }}), encoding="utf-8")
        proc = await asyncio.create_subprocess_exec(
            '/opt/zeuscode/hermes/bin/python', "-IB", str(Path(__file__).resolve()),
            env={"HOME": home, "HERMES_HOME": home, "PATH": "/usr/bin:/bin"}, cwd=home,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            data, _ = await proc.communicate(json.dumps({"topic": topic, "key": key}).encode())
        finally:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()
        if proc.returncode or len(data) > 65536:
            raise ValueError("Hermes did not complete")
        result = json.loads(data)
        if not isinstance(result, dict):
            raise ValueError("Invalid Hermes reply")
        if result.get("error"):
            raise ProviderFailure(result["error"])
        answer = result.get("content")
        if (result.get("model_calls") != 1 or result.get("finish_reason") != "stop"
                or not isinstance(answer, str) or not answer.strip() or len(answer) > 16000):
            raise ValueError("Incomplete Hermes proposal")
        return answer.strip()


def _local_only(event, args):
    if event == "socket.connect":
        if (args[1] != ("127.0.0.1", 18080)
                or not getattr(_TRANSPORT_STATE, "active", False)):
            raise PermissionError("Only the bounded local Qwen request is allowed")
    if event in {"os.system", "subprocess.Popen", "os.posix_spawn"}:
        raise PermissionError("No command execution")


def _install_transport_guard(client, response_format, observed):
    """Guard only the model client's selected synchronous transport, including retries."""
    import httpx

    transport = client._transport_for_url(httpx.URL("http://127.0.0.1:18080/v1/chat/completions"))
    # Hermes recreates client views during a turn; their endpoint pool is shared.
    transport = getattr(transport, "_inner", transport)
    original = transport.handle_request
    lock = threading.Lock()

    def bounded(request):
        if (request.method != "POST" or str(request.url) != "http://127.0.0.1:18080/v1/chat/completions"):
            observed.setdefault("error", "provider_response")
            raise PermissionError("Unexpected Hermes HTTP request")
        with lock:
            if observed["model_calls"]:
                observed.setdefault("error", "provider_response")
                raise PermissionError("Hermes model call budget exhausted")
            observed["model_calls"] = 1
        payload = json.loads(request.read())
        if not isinstance(payload, dict) or payload.get("tools"):
            observed["error"] = "provider_response"
            raise ValueError("Hermes tools are disabled")
        payload.update(model="ZEUSCODE", stream=False, max_tokens=8192, temperature=0,
                       response_format=response_format, id_slot=0,
                       chat_template_kwargs={"enable_thinking": True}, reasoning_effort="medium")
        payload.pop("max_completion_tokens", None)
        payload.pop("max_output_tokens", None)
        payload.pop("tool_choice", None)
        headers = [(key, value) for key, value in request.headers.multi_items()
                   if key.lower() != "content-length"]
        extensions = dict(request.extensions)
        extensions["timeout"] = {**extensions.get("timeout", {}), "read": 605.0}
        prepared = httpx.Request("POST", request.url, headers=headers,
                                 json=payload, extensions=extensions)
        observed["request_profile"] = {
            "enable_thinking": payload["chat_template_kwargs"]["enable_thinking"],
            "reasoning_effort": payload["reasoning_effort"],
            "max_tokens": payload["max_tokens"],
            "read_timeout": prepared.extensions["timeout"]["read"],
        }
        _TRANSPORT_STATE.active = True
        try:
            response = original(prepared)
            data = response.read()
        except httpx.RequestError:
            observed.setdefault("error", "network")
            raise
        finally:
            _TRANSPORT_STATE.active = False
        if response.status_code != 200 or len(data) > 65536:
            observed["error"] = ("auth" if response.status_code in {401, 403}
                                 else "quota" if response.status_code in {402, 429}
                                 else "provider_response")
            raise ValueError("Hermes provider failure")
        try:
            body = json.loads(data)
            choice = body["choices"][0]
            message = choice["message"]
            observed["finish_reason"] = choice.get("finish_reason")
            observed["content"] = message["content"]
            reasoning = message.get("reasoning_content")
            if isinstance(reasoning, str):
                observed["reasoning_observed"] = bool(reasoning)
                observed["reasoning_characters"] = len(reasoning)
            observed["token_usage"] = {}
            usage = body.get("usage")
            if isinstance(usage, dict):
                for field in ("prompt_tokens", "completion_tokens", "total_tokens", "reasoning_tokens"):
                    value = usage.get(field)
                    if field == "reasoning_tokens" and value is None:
                        details = usage.get("completion_tokens_details")
                        if isinstance(details, dict):
                            value = details.get(field)
                    if type(value) is int or (type(value) is float and math.isfinite(value)):
                        observed["token_usage"][field] = value
        except (ValueError, KeyError, TypeError, IndexError):
            observed["error"] = "provider_response"
            raise ValueError("Invalid Hermes provider reply") from None
        if observed["finish_reason"] != "stop":
            observed["error"] = "truncated" if observed["finish_reason"] == "length" else "provider_response"
            raise ValueError("Incomplete Hermes provider reply")
        return response

    transport.handle_request = bounded


def _main():
    import os

    payload = json.load(sys.stdin)
    envelope = json.loads(payload["topic"])
    response_format = envelope.pop("response_format")
    instructions = envelope.pop("instructions")
    if not isinstance(response_format, dict) or response_format.get("type") != "json_schema":
        raise ValueError("Missing proposal schema")
    output = os.dup(1)
    os.dup2(2, 1)
    sys.path[:0] = ['/opt/zeuscode/hermes/runtime', '/opt/zeuscode/venv/lib/python3.13/site-packages', '/opt/zeuscode/hermes/vendor']
    observed = {"model_calls": 0}
    sys.addaudithook(_local_only)
    sys.path.insert(0, "/opt/zeuscode/hermes")
    try:
        from run_agent import AIAgent

        agent = AIAgent(
            provider="custom", api_mode="chat_completions", model="ZEUSCODE",
            base_url="http://127.0.0.1:18080/v1", api_key=payload["key"],
            enabled_toolsets=[], skip_memory=True, skip_context_files=True,
            save_trajectories=False, quiet_mode=True, max_iterations=1, max_tokens=8192,
        )
        if getattr(agent, "tools", None):
            raise ValueError("Unexpected Hermes tools")
        agent._disable_streaming = True
        agent._disable_streaming_seed = True
        agent._api_max_attempts = 1
        agent._auto_recovery_cycles = 0
        agent.client.max_retries = 0
        _install_transport_guard(agent.client._client, response_format, observed)
        result = agent.run_conversation(
            user_message=json.dumps(envelope, ensure_ascii=False, allow_nan=False),
            system_message=instructions,
        )
        if (not isinstance(result, dict) or result.get("error") or result.get("failed")
                or not result.get("final_response") or observed.get("model_calls") != 1
                or observed.get("finish_reason") != "stop"):
            observed.setdefault("error", "provider_response")
    except Exception:
        observed.setdefault("error", "provider_response")
    with os.fdopen(output, "w") as stream:
        json.dump(observed, stream)


if __name__ == "__main__":
    _main()
