import asyncio
from contextlib import asynccontextmanager, suppress
import hmac
import json
import time
import uuid

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from .config import SCOPE_PATTERN, Settings
from .contracts import ComboError
from .engine import ComboEngine
from .memory import MemoryStore


SLOT_FILE = "omp-zeuscode-low.bin"


def error(message, code, status):
    return JSONResponse({"error": {"message": message, "type": code, "code": code}}, status_code=status)


def scope_for(body, default_scope):
    metadata = body.get("metadata", {})
    if not isinstance(metadata, dict):
        raise ValueError("metadata must be an object")
    if "scope" in metadata:
        scope = metadata["scope"]
        if not isinstance(scope, str) or not SCOPE_PATTERN.fullmatch(scope):
            raise ValueError("invalid metadata.scope")
        return scope
    if not isinstance(default_scope, str) or not SCOPE_PATTERN.fullmatch(default_scope):
        raise ValueError("invalid default scope")
    return default_scope


def create_app(settings=None, engine=None, memory=None):
    @asynccontextmanager
    async def lifespan(app):
        app.state.settings = settings or Settings.from_env()
        app.state.memory = memory if memory is not None else MemoryStore(app.state.settings.database_path)
        app.state.engine = engine if engine is not None else ComboEngine(app.state.settings, app.state.memory)
        app.state.gate = asyncio.Lock()
        app.state.client = httpx.AsyncClient(timeout=30.0)
        try:
            yield
        finally:
            await app.state.client.aclose()
            if engine is None:
                await app.state.engine.aclose()
            if memory is None:
                app.state.memory.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def authenticate(request, call_next):
        try:
            key = request.app.state.settings.gateway_key()
        except (OSError, UnicodeError):
            return error("Gateway authentication unavailable", "authentication_unavailable", 503)
        authorization = request.headers.get("authorization", "")
        scheme, separator, supplied = authorization.partition(" ")
        if not key or not separator or scheme.lower() != "bearer" or not hmac.compare_digest(supplied.encode(), key.encode()):
            return error("Invalid bearer token", "invalid_api_key", 401)
        return await call_next(request)

    async def read_json(request):
        limit = request.app.state.settings.max_request_bytes
        size = 0
        chunks = []
        async for chunk in request.stream():
            size += len(chunk)
            if size > limit:
                raise ComboError("Request body too large", code="request_too_large", status=413)
            chunks.append(chunk)
        try:
            value = json.loads(b"".join(chunks))
        except (ValueError, UnicodeError):
            raise ComboError("Invalid JSON", code="invalid_request", status=400)
        if not isinstance(value, dict):
            raise ComboError("Request must be an object", code="invalid_request", status=400)
        return value

    @app.exception_handler(ComboError)
    async def combo_error(request, exc):
        return error(str(exc), exc.code, exc.status)

    @app.get("/health")
    async def health(request: Request):
        settings = request.app.state.settings
        try:
            key_present = bool(settings.deepseek_key())
        except (OSError, UnicodeError):
            key_present = False
        try:
            response = await request.app.state.client.get(settings.qwen_url.rstrip("/") + "/health", headers={"Authorization": request.headers["authorization"]})
            qwen_ready = response.is_success
        except httpx.HTTPError:
            qwen_ready = False
        ready = key_present and qwen_ready
        return JSONResponse({"status": "ok" if ready else "unavailable", "qwen_ready": qwen_ready, "deepseek_key_present": key_present, "memory_scope": settings.default_scope}, status_code=200 if ready else 503)

    @app.get("/v1/models")
    async def models(request: Request):
        return {"object": "list", "data": [{"id": request.app.state.settings.public_model, "object": "model", "created": 0, "owned_by": "zeuscode", "context_length": 131072}]}

    @app.post("/v1/chat/completions")
    async def chat(request: Request):
        body = await read_json(request)
        settings = request.app.state.settings
        messages = body.get("messages")
        if body.get("model") != settings.public_model or not isinstance(messages, list) or not messages or any(not isinstance(m, dict) or not isinstance(m.get("role"), str) or "content" not in m and "tool_calls" not in m for m in messages):
            return error("Invalid model or messages", "invalid_request", 400)
        if "stream" in body and not isinstance(body["stream"], bool):
            return error("stream must be a boolean", "invalid_request", 400)
        if "tools" in body and not isinstance(body["tools"], list):
            return error("tools must be an array", "invalid_request", 400)
        try:
            scope = scope_for(body, settings.default_scope)
            key_present = bool(settings.deepseek_key())
        except ValueError as exc:
            return error(str(exc), "invalid_request", 400)
        except (OSError, UnicodeError):
            key_present = False
        if not key_present:
            return error("DeepSeek key unavailable", "provider_unavailable", 503)
        if request.app.state.gate.locked():
            return error("Another request is active", "busy", 409)
        await request.app.state.gate.acquire()
        run_id = str(uuid.uuid4())
        created = int(time.time())
        response_id = "chatcmpl-" + run_id

        async def run():
            return await request.app.state.engine.run_chat(body, run_id=run_id, scope=scope)

        def completion(result):
            return {"id": response_id, "object": "chat.completion", "created": created, "model": settings.public_model, "choices": [{"index": 0, "message": result.message, "finish_reason": result.finish_reason}], "usage": result.usage, "upstream_usage": result.trace.get("upstream_usage"), "usage_accounting": "logical_client_context"}

        if not body.get("stream", False):
            task = asyncio.create_task(run())
            try:
                while not task.done():
                    done, _ = await asyncio.wait({task}, timeout=0.25)
                    if not done and await request.is_disconnected():
                        task.cancel()
                        with suppress(asyncio.CancelledError):
                            await task
                        return Response(status_code=499)
                return JSONResponse(completion(await task))
            finally:
                if not task.done():
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task
                request.app.state.gate.release()

        async def events():
            task = asyncio.create_task(run())
            try:
                while not task.done():
                    done, _ = await asyncio.wait({task}, timeout=10)
                    if not done:
                        yield ": review in progress\n\n"
                result = await task
                delta = dict(result.message)
                delta.pop("role", None)
                if isinstance(delta.get("tool_calls"), list):
                    delta["tool_calls"] = [{"index": i, **call} for i, call in enumerate(delta["tool_calls"])]
                delta = {"role": "assistant", **delta}
                chunk = {"id": response_id, "object": "chat.completion.chunk", "created": created, "model": settings.public_model, "choices": [{"index": 0, "delta": delta, "finish_reason": result.finish_reason}], "usage": result.usage, "upstream_usage": result.trace.get("upstream_usage"), "usage_accounting": "logical_client_context"}
                yield "data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n"
                yield "data: [DONE]\n\n"
            except ComboError as exc:
                yield "data: " + json.dumps({"error": {"message": str(exc), "type": exc.code, "code": exc.code}}) + "\n\n"
            except Exception:
                yield "data: " + json.dumps({"error": {"message": "Combo request failed", "type": "server_error", "code": "server_error"}}) + "\n\n"
            finally:
                if not task.done():
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task
                request.app.state.gate.release()

        return StreamingResponse(events(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.get("/slots")
    async def slots(request: Request):
        try:
            response = await request.app.state.client.get(request.app.state.settings.qwen_url.rstrip("/") + "/slots", headers={"Authorization": request.headers["authorization"]})
            response.raise_for_status()
            slots_data = response.json()
        except (httpx.HTTPError, ValueError):
            return error("Qwen slots unavailable", "provider_unavailable", 502)
        if request.app.state.gate.locked() and isinstance(slots_data, list):
            for slot in slots_data:
                if isinstance(slot, dict) and slot.get("id") == 1:
                    slot["is_processing"] = True
        return JSONResponse(slots_data)

    @app.post("/slots/1")
    async def slot_action(request: Request, action: str = ""):
        if action not in ("save", "restore"):
            return error("Invalid slot action", "invalid_request", 400)
        body = await read_json(request)
        if body != {"filename": SLOT_FILE}:
            return error("Invalid slot filename", "invalid_request", 400)
        if request.app.state.gate.locked():
            return error("Another request is active", "busy", 409)
        await request.app.state.gate.acquire()
        try:
            response = await request.app.state.client.post(request.app.state.settings.qwen_url.rstrip("/") + "/slots/1", params={"action": action}, json=body, headers={"Authorization": request.headers["authorization"]})
            return Response(content=response.content, status_code=response.status_code, media_type=response.headers.get("content-type", "application/json"))
        except httpx.HTTPError:
            return error("Qwen slot action unavailable", "provider_unavailable", 502)
        finally:
            request.app.state.gate.release()

    @app.get("/v1/runs/{run_id}")
    async def get_run(request: Request, run_id: str):
        result = request.app.state.memory.get_run(run_id)
        return result if result is not None else error("Run not found", "not_found", 404)

    @app.get("/v1/lessons")
    async def lessons(request: Request, scope: str, limit: int = 8):
        if not SCOPE_PATTERN.fullmatch(scope) or not 1 <= limit <= 100:
            return error("Invalid scope or limit", "invalid_request", 400)
        return {"data": request.app.state.memory.list_lessons(scope, limit)}

    @app.post("/v1/feedback")
    async def feedback(request: Request):
        body = await read_json(request)
        if not isinstance(body.get("run_id"), str) or not isinstance(body.get("accepted"), bool) or not isinstance(body.get("lesson_ids"), list) or any(not isinstance(x, str) for x in body["lesson_ids"]) or not isinstance(body.get("evidence"), str):
            return error("Invalid feedback", "invalid_request", 400)
        try:
            return request.app.state.memory.feedback(body["run_id"], body["accepted"], body["lesson_ids"], body["evidence"])
        except (ValueError, KeyError) as exc:
            return error(str(exc), "invalid_request", 400)

    @app.delete("/v1/lessons/{lesson_id}")
    async def delete_lesson(request: Request, lesson_id: str, scope: str):
        if not SCOPE_PATTERN.fullmatch(scope):
            return error("Invalid scope", "invalid_request", 400)
        if not request.app.state.memory.delete_lesson(scope, lesson_id):
            return error("Lesson not found", "not_found", 404)
        return {"deleted": True, "id": lesson_id}

    return app


app = create_app()
