#!/usr/bin/env python3
"""Temporary Linux candidate harness; no listener, service, or simulated answers.

stdin:  one JSON object per line: {"id": <string|integer|null>, "payload": <JSON>}.
stdout: {"status":"READY"}, then {"id":..., "http":<status|null>, "body":...}.
JSON response bodies remain JSON; non-JSON bodies (including SSE) remain strings.
http=null means a harness/protocol failure, not an application HTTP response.
EOF, {"stop":true}, or 24 consumed request lines ends the single lifespan.
The entire asynchronous run has one 660-second deadline; expiry is an error.
Run with the candidate's Python environment and candidate package on sys.path.
"""

import asyncio
import json
import os
from pathlib import Path
import sys
import runpy

import httpx


MAX_REQUESTS = 24
PROCESS_SECONDS = 660
KEY_PATH = Path("/etc/zeuscode/gateway.key")






def emit(output, record, key):
    encoded = json.dumps(record, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    # Fail closed even if an application response or request id reflects the key.
    escaped_key = json.dumps(key, ensure_ascii=False)[1:-1]
    if key in encoded or escaped_key in encoded:
        encoded = '{"id":null,"http":null,"body":{"error":"secret_output_blocked"}}'
    output.write(encoded + "\n")
    output.flush()


def harness_error(output, ident, code, key):
    emit(output, {"id": ident, "http": None, "body": {"error": code}}, key)


async def exchange(client, reader, output, key):
    for _ in range(MAX_REQUESTS):
        line = await reader.readline()
        if not line:
            return
        try:
            envelope = json.loads(line)
        except (ValueError, UnicodeError, RecursionError):
            harness_error(output, None, "invalid_json", key)
            continue
        if isinstance(envelope, dict) and set(envelope) == {"stop"} and envelope["stop"] is True:
            return
        if not isinstance(envelope, dict) or set(envelope) != {"id", "payload"}:
            harness_error(output, None, "invalid_envelope", key)
            continue
        ident = envelope["id"]
        if ident is not None and type(ident) not in (str, int):
            harness_error(output, None, "invalid_id", key)
            continue
        try:
            response = await client.post("/v1/chat/completions", json=envelope["payload"])
            try:
                body = response.json()
            except (ValueError, UnicodeError):
                body = response.text
            emit(output, {"id": ident, "http": response.status_code, "body": body}, key)
        except (TimeoutError, asyncio.CancelledError):
            raise
        except Exception:
            # Never include exception text, request contents, or credentials.
            harness_error(output, ident, "request_failed", key)


async def main(output):
    async with asyncio.timeout(PROCESS_SECONDS):
        key = KEY_PATH.read_text(encoding="utf-8").strip()
        if not key:
            raise RuntimeError("Gateway key is unavailable")
        from zeuscode_combo import advisor_gateway
        trace = runpy.run_path(str(Path(__file__).with_name('candidate-joint-harness.py')))

        reader = asyncio.StreamReader(limit=sys.maxsize)
        protocol = asyncio.StreamReaderProtocol(reader)
        stdin_transport, _ = await asyncio.get_running_loop().connect_read_pipe(
            lambda: protocol, sys.stdin.buffer
        )
        try:
            async with httpx.AsyncClient(
                transport=trace['ApprovedProviders'](retries=0, trust_env=False),
                trust_env=False,
                follow_redirects=False,
                timeout=605,
            ) as upstream:
                app = advisor_gateway.create_app(client=upstream)
                async with app.router.lifespan_context(app):
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app, raise_app_exceptions=True),
                        base_url="http://candidate.invalid",
                        headers={"Authorization": "Bearer " + key},
                        trust_env=False,
                        follow_redirects=False,
                        timeout=605,
                    ) as client:
                        emit(output, {"status": "READY"}, key)
                        await exchange(client, reader, output, key)
        finally:
            stdin_transport.close()
            record = {name: trace[name] for name in ('hermes_events', 'provider_events', 'recovery_trace')}
            Path(__file__).with_name('candidate-project-model-trace.json').write_text(
                json.dumps(record, ensure_ascii=False, allow_nan=False), encoding='utf-8'
            )


if __name__ == "__main__":
    # Reserve the original stdout for protocol records, including against fd-level
    # writes from imported dependencies. Ordinary diagnostics go to stderr.
    with os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8", buffering=1) as output:
        sys.stdout.flush()
        os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
        try:
            asyncio.run(main(output))
        except (TimeoutError, asyncio.CancelledError):
            raise
        except Exception:
            sys.stderr.write("Candidate harness failed; details suppressed.\n")
            raise SystemExit(1) from None
