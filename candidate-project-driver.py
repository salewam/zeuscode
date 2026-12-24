"""Drive real project changes through an existing ASGI AsyncClient.

Contract:
    await exercise(client, headers, root, goal, execute)

client is an already configured httpx.AsyncClient (including ASGI transport).
headers is the caller's authenticated header mapping. root is the absolute
project directory. goal is a complete user request naming the target file;
a literal {root} placeholder is expanded. If root is absent from the goal,
the project directory is appended without inventing a target file or patch.
Use a fresh client identity with joint participation for each exercise.
execute is an async callback accepting the exact issued tool-call dictionary
and returning its real, complete receipt string. It alone executes commands.

The caller authorizes this exercise's read, provider sharing, and write.
Each authorization is still submitted separately with the server's token.
The driver never supplies a patch, replaces a provider, or invents a receipt.
The return value is JSON-compatible, including on protocol/execution errors.
ok means the gateway confirmed write plus readback, not program correctness.
Cancellation is not swallowed. A failed write attempt is never retried here.
"""

import base64
import json
import os
import re
import shlex


async def exercise(client, headers, root, goal, execute):
    journal = {
        "ok": False,
        "root": None,
        "goal": goal if isinstance(goal, str) else None,
        "statuses": [],
        "consents": [],
        "actions": [],
        "final_answer": None,
        "error": None,
        "behavior_verified": False,
    }
    messages = []
    current_message = None
    current_status = None
    task_id = None
    target_path = None
    phase = "input"

    def require(condition, message):
        if not condition:
            raise ValueError(message)

    async def post():
        nonlocal current_message, current_status
        response = await client.post(
            "/v1/chat/completions",
            headers=headers,
            json={
                "model": "ZEUSCODE",
                "messages": messages,
                "stream": False,
                "tools": [{"type": "function", "function": {"name": "bash"}}],
            },
        )
        entry = {"phase": phase, "http_status": response.status_code}
        journal["statuses"].append(entry)
        require(response.status_code == 200,
                "Gateway returned HTTP " + str(response.status_code))
        body = response.json()
        require(isinstance(body, dict), "Gateway response is not an object")
        current_status = body.get("zeuscode_status")
        entry["status"] = current_status
        require(isinstance(current_status, dict), "Missing zeuscode_status")
        choices = body.get("choices")
        require(isinstance(choices, list) and len(choices) == 1
                and isinstance(choices[0], dict), "Expected one response choice")
        current_message = choices[0].get("message")
        require(isinstance(current_message, dict)
                and current_message.get("role") == "assistant",
                "Missing assistant message")
        entry["message"] = current_message
        journal["final_answer"] = current_message.get("content")
        messages.append(current_message)

    async def consent(reason, command):
        require(current_status.get("status") == "needs_confirmation"
                and current_status.get("reason") == reason,
                "Expected consent: " + reason)
        require(not current_message.get("tool_calls"),
                "Consent response unexpectedly contains tool calls")
        content = current_message.get("content")
        require(isinstance(content, str), "Consent prompt is not text")
        matches = re.findall(re.escape(command) + r" [a-f0-9]{32}(?![a-f0-9])", content)
        require(len(set(matches)) == 1, "Missing or ambiguous consent token")
        text = matches[0]
        journal["consents"].append({"phase": phase, "reason": reason, "text": text})
        messages.append({"role": "user", "content": text})
        await post()

    async def act(kind):
        nonlocal task_id, target_path
        require(current_status.get("status") == "pending",
                "Expected issued action: " + kind)
        calls = current_message.get("tool_calls")
        require(isinstance(calls, list) and len(calls) == 1,
                "Expected exactly one issued tool call")
        call = calls[0]
        require(isinstance(call, dict) and isinstance(call.get("id"), str)
                and bool(call["id"]) and call.get("type") == "function",
                "Invalid issued tool-call identity")
        function = call.get("function")
        require(isinstance(function, dict) and function.get("name") == "bash",
                "Expected an issued bash tool call")
        arguments = json.loads(function["arguments"])
        require(isinstance(arguments, dict)
                and isinstance(arguments.get("command"), str),
                "Missing issued command")
        words = shlex.split(arguments["command"])
        require(bool(words), "Empty issued command")
        action = json.loads(base64.urlsafe_b64decode(words[-1]))
        require(isinstance(action, dict) and action.get("kind") == kind,
                "Issued action kind does not match the current phase")
        require(action.get("root") == journal["root"],
                "Issued action targets a different project")
        require(isinstance(action.get("task_id"), str) and bool(action["task_id"])
                and isinstance(action.get("path"), str) and bool(action["path"]),
                "Missing project action identity")
        if task_id is None:
            task_id, target_path = action["task_id"], action["path"]
        require(action["task_id"] == task_id and action["path"] == target_path,
                "Issued action changed task or target file")
        entry = {
            "phase": phase,
            "kind": kind,
            "state": "issued",
            "tool_call": json.loads(json.dumps(call)),
            "action": action,
            "receipt": None,
        }
        journal["actions"].append(entry)
        entry["state"] = "execution_started"
        receipt = await execute(call)
        require(isinstance(receipt, str) and bool(receipt.strip()),
                "execute must return a nonempty real receipt string")
        entry["receipt"] = receipt
        entry["state"] = "receipt_returned"
        messages.append({"role": "tool", "tool_call_id": entry["tool_call"]["id"],
                         "content": receipt})
        await post()
        entry["gateway_status"] = current_status

    try:
        root = os.fspath(root)
        require(isinstance(root, str) and os.path.isabs(root),
                "root must be an absolute project directory")
        journal["root"] = root
        require(isinstance(goal, str) and bool(goal.strip()), "goal must be nonempty text")
        goal = goal.replace("{root}", root)
        if root not in goal:
            goal += "\nПроект: " + root
        journal["goal"] = goal
        messages.append({"role": "user", "content": goal})
        phase = "request"
        await post()
        phase = "read_consent"
        await consent("awaiting_read_consent", "Разрешаю чтение")
        phase = "read"
        await act("read")
        phase = "sharing_consent"
        await consent("awaiting_sharing_consent", "Разрешаю передачу")
        phase = "preview"
        await act("preview")
        phase = "write_consent"
        await consent("awaiting_write_consent", "Применить")
        phase = "write"
        await act("write")
        phase = "readback"
        await act("verify")
        phase = "final"
        require(current_status.get("status") == "applied_unverified"
                and current_status.get("reason") == "readback_matches",
                "Gateway did not confirm the written file's readback")
        require(not current_message.get("tool_calls"),
                "Unexpected further action after readback")
        require(isinstance(journal["final_answer"], str)
                and bool(journal["final_answer"].strip()), "Missing final answer")
        journal["ok"] = True
    except Exception as exc:
        journal["error"] = {"phase": phase, "type": type(exc).__name__, "message": str(exc)}
    return journal
