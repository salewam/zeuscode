import asyncio
from contextlib import asynccontextmanager, suppress
import hashlib
import hmac
import json
from pathlib import Path
import re
import time
import uuid

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from .advisor import extract_topic, _safe_text

from .project_consent import Consents, LegacyTask
import secrets
from . import humanize
from . import team_work
import time
GATEWAY_KEY = Path('/etc/zeuscode/gateway.key')
DEEPSEEK_KEY = Path('/etc/zeuscode/deepseek.key')
UPSTREAM = 'http://127.0.0.1:18080'
from . import project_overview

from .modes import participation as task_participation
from .modes import output_format as task_output_format
from .modes import route as task_route
from . import project_analysis, check_runtime
from .team_recovery import Check
from .team_recovery import Result as TeamResult
from .agent_checks import literal_checks
from .project_notes import Notes
from .advisor import _ADVISOR_MENTION
from . import project_bridge as projects

HOP_HEADERS = {'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization',
               'te', 'trailer', 'transfer-encoding', 'upgrade', 'host', 'authorization'}
ROUTES = {('GET', '/health'), ('GET', '/v1/models'), ('GET', '/slots'),
          ('POST', '/v1/chat/completions')}
SYSTEM_PROMPT = (
    'Ты Qwen, отвечай по-русски кратко и честно. На приветствие ответь приветствием. '
    'Ты работаешь без истории и видишь только текущее сообщение пользователя. Не придумывай факты. '
    'Не утверждай, что выполнил действия, изменил или прочитал файлы, '
    'помнишь прошлые сообщения или имеешь доступ к памяти, инструментам и внешним данным, '
    'если это не предоставлено в текущем сообщении. Прямо говори об ограничениях.'
)

CAPABILITIES = ('Я ZEUSCODE на базе Qwen. Отвечаю на текстовые вопросы, объясняю код и помогаю с задачами. '
                'По упоминанию DeepSeek могу запросить его мнение. Изображения и вложения здесь не принимаются. ')

ACCESS = ('История переписки и память OMP мне не передаются. По явной команде OMP может показать '
          'структуру выбранной папки на рабочем столе, но не полный код. Укажите путь и «исследуй проект».')
SYSTEM_PROMPT += ' Возможности ZEUSCODE: ' + ACCESS


def _project_request(text):
    # Strip routing modifiers only for the action matcher, never for consent or the path.
    root, _, action = ' '.join(text.split()).partition(' ')
    if not root.startswith('/Users/money/Desktop/') or len(action) > 320:
        return None
    while action:
        head, _, tail = action.partition(' ')
        if head.casefold() in ('вместе', 'пожалуйста', 'полностью'):
            action = tail
            continue
        candidate = tail if head.casefold() in ('с', 'со', 'без') else action
        name = _ADVISOR_MENTION.match(candidate)
        if not name:
            break
        action = candidate[name.end():].lstrip(' ,:—-')
    return projects.ROOT.fullmatch(root + ' ' + action)


def _free_task(text):
    before, marker, after = text.partition('/Users/money/Desktop/')
    parts = after.split(maxsplit=1)
    if not marker or not parts or after[0].isspace() or '/' in before:
        return None
    root = marker + parts[0]
    goal = ' '.join(' '.join([before, *parts[1:]]).split())
    if not goal or len(goal) > 250 or '/' in goal or not projects.ROOT.fullmatch(root + ' исследуй'):
        return None
    return root, goal


async def _suggest_read(state, task, parsed, *, task_context: LegacyTask):
    task_context.ensure_active()
    root, goal = task
    command = f'{root} исследуй {goal}'
    if not _project_request(command):
        return 'Уточните, что проверить в проекте. Пока ничего не прочитано и не отправлено.'
    prompt = (f'Прочитаю доступные Python-фрагменты проекта {root} для задачи: {goal}. '
              'Без изменений; передача внешнему участнику требует отдельного согласия. '
              'Для чтения ответьте «Прочитай» в течение срока разрешения, не позднее 3 минут. '
              f'Подтверждение: {secrets.token_hex(16)}')
    if len(state.proposals) >= 128:
        state.proposals.pop(next(iter(state.proposals)))
    state.proposals[prompt] = (min(time.monotonic() + 180, task_context.deadline), task, command, task_context, False)
    return prompt


def _project_input(text):
    match = re.match(r'^агент\s*:\s*', text, re.I)
    if match:
        command = text[match.end():].strip()
        if '/Users/money/Desktop/' in command or command.casefold().rstrip('.!') in (
            'прочитай', 'разрешаю', 'разрешаю передачу фрагментов', 'разрешаю передачу текста', 'отмена', 'отказ', 'не разрешаю',
        ):
            return command
    return text


def _approved_read(state, messages, turn):
    if len(messages) < 3 or not isinstance(messages[-2], dict) or messages[-2].get('role') != 'assistant' or messages[-2].get('tool_calls'):
        return None
    prompt = messages[-2].get('content')
    if not isinstance(prompt, str):
        return None
    entry = state.proposals.get(prompt.strip())
    if not entry or entry[0] <= time.monotonic():
        return None
    original = _project_input(user_text({'model': 'ZEUSCODE', 'messages': [messages[-3]]}))
    if entry[1] != _free_task(original) or bool(turn) != entry[4]:
        return None
    entry[3].ensure_active()
    if not turn:
        state.proposals[prompt.strip()] = (*entry[:4], True)
    return entry[2], entry[3]


def _project_text(text):
    # Move only a project root, never a file edit or note, into command position.
    before, marker, after = text.partition('/Users/money/Desktop/')
    if not marker or not before or '/' in before:
        return text
    parts = after.split(maxsplit=1)
    if not parts or after[0].isspace():
        return text
    candidate = ' '.join((marker + parts[0], before.strip(), *parts[1:]))
    consent = ' разрешаю передачу фрагментов'
    if candidate.casefold().endswith(consent) and not text.casefold().endswith(consent):
        return text
    return candidate if _project_request(candidate) else text


def error(message, code, status):
    return JSONResponse({'error': {'message': message, 'type': code, 'code': code}}, status_code=status)


def read_key(path):
    return path.read_text(encoding='utf-8').strip()


def headers_without_hop(headers):
    connection = headers.get('connection', '')
    excluded = HOP_HEADERS | {part.strip().lower() for part in connection.split(',')}
    return [(key.decode('latin-1'), value.decode('latin-1')) for key, value in headers.raw
            if key.decode('latin-1').lower() not in excluded]


def user_text(body):
    if not isinstance(body, dict) or body.get('model', 'ZEUSCODE') != 'ZEUSCODE':
        raise ValueError('Укажите модель ZEUSCODE и отправьте корректный запрос.')
    messages = body.get('messages')
    if not isinstance(messages, list) or not messages:
        raise ValueError('Добавьте сообщение пользователя.')
    message = messages[-1]
    if (not isinstance(message, dict) or message.get('role') != 'user'
            or set(message) - {'role', 'content', 'name'}):
        raise ValueError('Последним должно быть обычное сообщение пользователя без вложений.')
    content = message.get('content')
    if isinstance(content, str):
        texts = [content]
    elif isinstance(content, list):
        texts = []
        for block in content:
            if (not isinstance(block, dict) or set(block) - {'type', 'text', 'cache_control'}
                    or block.get('type') != 'text' or not isinstance(block.get('text'), str)):
                raise ValueError('Отправьте только текст, без изображений и вложений.')
            texts.append(block['text'])
    else:
        raise ValueError('Отправьте сообщение обычным текстом.')

    remaining = []
    for text in texts:
        if re.search(r'ai-memory\s*:\s*pending\s+handoff', text, re.IGNORECASE):
            raise ValueError('Удалите передачу контекста ai-memory и отправьте только свой вопрос.')
        while True:
            match = re.match(r'^<system-(?P<tag>reminder|notice)>(?P<body>.*?)</system-(?P=tag)>', text, re.IGNORECASE | re.DOTALL)
            if not match:
                break
            if re.search(r'<\s*/?\s*system(?:\b|-)', match['body'], re.IGNORECASE):
                raise ValueError('Удалите скрытые системные инструкции и повторите запрос.')
            text = text[match.end():]
        if text.strip():
            remaining.append(text.strip())
    if len(remaining) != 1:
        raise ValueError('Отправьте один понятный текстовый запрос без скрытого контекста.')
    text = remaining[0]
    if re.search(r'<\s*/?\s*system(?:\b|-)', text, re.IGNORECASE):
        raise ValueError('Удалите скрытые системные инструкции и повторите запрос.')
    if re.search(r'ai-memory\s*:\s*pending\s+handoff', text, re.IGNORECASE):
        raise ValueError('Удалите передачу контекста ai-memory и отправьте только свой вопрос.')
    text.encode('utf-8')
    return text


def validate_chat(incoming):
    if isinstance(incoming, dict) and any(key in incoming for key in ('attachments', 'images', 'files', 'audio')):
        raise ValueError('Удалите вложения и отправьте только текст.')
    text = user_text(incoming)
    stream = incoming.get('stream', False)
    if not isinstance(stream, bool):
        raise ValueError('Параметр stream должен быть true или false.')
    options = incoming.get('stream_options')
    if options is not None and (not isinstance(options, dict) or set(options) - {'include_usage'}
                                or ('include_usage' in options and not isinstance(options['include_usage'], bool))):
        raise ValueError('Проверьте настройки потокового ответа.')
    prompt = SYSTEM_PROMPT + ' ' + humanize.PLAIN
    if re.search(r'\bjson\b|\bвопрос\b', text, re.I):
        prompt += '\nСоблюдай требуемый формат без вступлений. В JSON сохраняй исходный порядок элементов, если не требуется сортировка. Если просят только вопрос, задай его без пояснений.'
    parsed = {'model': 'ZEUSCODE', 'messages': [{'role': 'system', 'content': prompt},
                                               {'role': 'user', 'content': text}],
              'stream': stream, 'slot_id': 0, 'temperature': 0.4, 'repeat_penalty': 1.1,
              'repeat_last_n': 256, 'chat_template_kwargs': {'enable_thinking': False, 'reasoning_effort': 'off'}}
    if options is not None and 'include_usage' in options:
        parsed['stream_options'] = {'include_usage': options['include_usage']}
    return parsed, text


class _CompletionStream(StreamingResponse):
    def __init__(self, content, release, **kwargs):
        super().__init__(content, **kwargs)
        self._release = release

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            try:
                await self.body_iterator.aclose()
            finally:
                self._release()


def _completion_message(value):
    if isinstance(value, str):
        return {"role": "assistant", "content": value}
    if not isinstance(value, dict) or set(value) - {"role", "content", "tool_calls"}:
        raise ValueError("Invalid completion message")
    if value.get("role") != "assistant" or not isinstance(value.get("content", ""), (str, type(None))):
        raise ValueError("Invalid completion message")
    tools = value.get("tool_calls")
    if tools is not None:
        if not isinstance(tools, list) or not tools:
            raise ValueError("Invalid completion tool calls")
        for call in tools:
            if not isinstance(call, dict) or set(call) != {"id", "type", "function"}:
                raise ValueError("Invalid completion tool call")
            function = call["function"]
            if not isinstance(call["id"], str) or not call["id"] or call["type"] != "function":
                raise ValueError("Invalid completion tool call")
            if not isinstance(function, dict) or set(function) != {"name", "arguments"}:
                raise ValueError("Invalid completion function")
            if not isinstance(function["name"], str) or not function["name"] or not isinstance(function["arguments"], str):
                raise ValueError("Invalid completion function")
    elif not isinstance(value.get("content"), str):
        raise ValueError("Completion needs content or tool calls")
    return dict(value)


async def local_completion(result, stream, cleanup=None, *, metadata=None):
    ident = 'chatcmpl-' + uuid.uuid4().hex
    created = int(time.time())
    released = False

    def release():
        nonlocal released
        if not released:
            released = True
            if cleanup is not None:
                cleanup()

    def chunk(delta, finish=None):
        return {**(metadata or {}), 'id': ident, 'object': 'chat.completion.chunk', 'created': created,
                'model': 'ZEUSCODE', 'choices': [{'index': 0, 'delta': delta, 'finish_reason': finish}]}

    if stream:
        async def events():
            task = asyncio.create_task(result())
            try:
                while not task.done():
                    await asyncio.wait({task}, timeout=10)
                    if not task.done():
                        yield ': working\n\n'
                message = _completion_message(await task)
                delta = dict(message)
                if 'tool_calls' in delta:
                    delta['tool_calls'] = [dict(call, index=index) for index, call in enumerate(delta['tool_calls'])]
                finish = 'tool_calls' if message.get('tool_calls') else 'stop'
                yield 'data: ' + json.dumps(chunk(delta), ensure_ascii=False) + '\n\n'
                yield 'data: ' + json.dumps(chunk({}, finish), ensure_ascii=False) + '\n\n'
                yield 'data: [DONE]\n\n'
            except Exception:
                yield 'data: ' + json.dumps({'error': {'message': 'Не удалось получить ответ. Попробуйте ещё раз.', 'type': 'provider_error', 'code': 'provider_error'}}, ensure_ascii=False) + '\n\n'
                yield 'data: [DONE]\n\n'
            finally:
                if not task.done():
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task
                release()
        return _CompletionStream(events(), release, media_type='text/event-stream',
                                 headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})
    try:
        message = _completion_message(await result())
        finish = 'tool_calls' if message.get('tool_calls') else 'stop'
        return JSONResponse({**(metadata or {}), 'id': ident, 'object': 'chat.completion', 'created': created,
                             'model': 'ZEUSCODE', 'choices': [{'index': 0, 'message': message, 'finish_reason': finish}]})
    except Exception:
        return error('Не удалось получить ответ. Попробуйте ещё раз.', 'provider_error', 502)
    finally:
        release()


async def forward(request, client, body):
    try:
        headers = {} if request.url.path == '/health' else {'Authorization': 'Bearer ' + read_key(GATEWAY_KEY)}
        if body is not None:
            headers['Content-Type'] = 'application/json'
        upstream_request = httpx.Request(request.method, UPSTREAM + request.url.path, headers=headers, content=body)
        upstream = await client.send(upstream_request, stream=True)
    except (httpx.HTTPError, OSError, UnicodeError):
        return error('Основная модель недоступна. Попробуйте ещё раз.', 'upstream_error', 502)

    async def upstream_body():
        try:
            async for data in upstream.aiter_raw():
                yield data
        finally:
            await upstream.aclose()

    response = StreamingResponse(upstream_body(), status_code=upstream.status_code)
    response.raw_headers = [(key.encode('latin-1'), value.encode('latin-1'))
                            for key, value in headers_without_hop(upstream.headers)
                            if key.lower() != 'set-cookie']
    return response


def _consent_binding(messages, store):
    if len(messages) < 3 or not isinstance(messages[-2], dict):
        raise ValueError('Нет запроса подтверждения.')
    warning = messages[-2]
    if warning.get('role') != 'assistant' or warning.get('tool_calls'):
        raise ValueError('Нет запроса подтверждения.')
    command = _project_input(user_text({'model': 'ZEUSCODE', 'messages': [messages[-3]]}))
    prompt = warning.get('content')
    if not isinstance(prompt, str):
        raise ValueError('Нет текста подтверждения.')
    prompt = prompt.strip()
    return command, prompt, store.task_for_prompt(prompt, command)


def _consent_reply(messages, store, turn, *, task_context=None):
    command, prompt, candidate = _consent_binding(messages, store)
    if not turn:
        if candidate is None:
            raise ValueError('Нет действующего подтверждения.')
        reply = _project_input(user_text({'messages': [messages[-1]]})).casefold().rstrip('.!')
        if candidate.consent_purpose == 'text':
            if reply != 'разрешаю передачу текста':
                raise ValueError('Подтвердите передачу только текста задачи.')
            _safe_text(command)
        elif reply == 'разрешаю передачу текста':
            raise ValueError('Согласие на текст не разрешает передачу фрагментов.')
        command, task_context = store.take(prompt, command)
    elif task_context is None:
        raise ValueError('Нет активной проектной задачи для результата чтения.')
    else:
        command, task_context = store.resume(prompt, command, task=task_context)
    if task_context.consent_purpose == 'text':
        return command, task_context
    return command + ' разрешаю передачу фрагментов', task_context


def _cancel_legacy(state, messages):
    task = None
    for index in range(len(messages) - 2, -1, -1):
        message = messages[index]
        task = projects.task_from_message(state.pending, message)
        if task is not None:
            break
        if not isinstance(message, dict) or message.get('role') != 'assistant' or not isinstance(message.get('content'), str) or index == 0:
            continue
        try:
            original = _project_input(user_text({'model': 'ZEUSCODE', 'messages': [messages[index - 1]]}))
        except ValueError:
            continue
        prompt = message['content'].strip()
        proposal = state.proposals.get(prompt)
        if proposal is not None and proposal[1] == _free_task(original):
            task = proposal[3]
        else:
            task = state.consents.task_for_prompt(prompt, original)
        if task is not None:
            break
    if task is None:
        return False
    state.consents.revoke(task)
    projects.revoke_pending(state.pending, task)
    for prompt, proposal in list(state.proposals.items()):
        if proposal[3] is task:
            del state.proposals[prompt]
    return True


def _structure_advice_requested(text):
    action = text.partition(' ')[2]
    return (any(_ADVISOR_MENTION.match(action[match.end():]) for match in re.finditer(r'\b(?:с|со)\s+', action, re.I))
            or re.search(r'\b(?:совет\w*|порекомендуй|рекомендац\w*)\b', action, re.I) is not None)


def team_status(result):
    return {
        'identity': result.identity,
        'status': result.status,
        'reason': result.reason,
        'calls': result.calls,
        'participation': result.participation,
        'evidence': [
            {'check_id': item.check_id, 'artifact_sha256': item.artifact_sha256,
             'status': item.status, 'reason': item.reason, 'origin': item.origin,
             'check_sha256': item.check_sha256}
            for item in result.evidence
        ],
        'disagreements': list(result.disagreements),
    }

def team_text(result):
    if result.answer:
        return result.answer
    labels = {
        'blocked': 'Задание заблокировано',
        'failed': 'Не удалось завершить задание',
        'cancelled': 'Задание отменено',
        'disagreement': 'Участники не разрешили существенное разногласие',
        'needs_clarification': 'Нужно уточнить задание',
        'refused': 'Задание отклонено',
    }
    return labels.get(result.status, 'Не удалось завершить задание') + '. Проверенного результата нет.'


def create_app(client=None, *, planner=None):
    @asynccontextmanager
    async def lifespan(app):
        app.state.client = client or httpx.AsyncClient(timeout=3600.0, trust_env=False)
        app.state.gate = asyncio.Lock()
        app.state.project_tasks = projects.ProjectStore()
        app.state.pending = {}
        app.state.notes = Notes()
        app.state.consents = Consents()
        app.state.proposals = {}
        try:
            yield
        finally:
            if client is None:
                await app.state.client.aclose()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware('http')
    async def authenticate(request, call_next):
        if (request.method, request.url.path) not in ROUTES:
            return error('Страница не найдена.', 'not_found', 404)
        if request.url.path == '/health':
            return await call_next(request)
        try:
            key = read_key(GATEWAY_KEY)
        except (OSError, UnicodeError):
            return error('Проверка доступа недоступна.', 'authentication_unavailable', 503)
        supplied = request.headers.get('authorization', '')
        if not key or not hmac.compare_digest(supplied.encode(), ('Bearer ' + key).encode()):
            return error('Неверный ключ доступа.', 'invalid_api_key', 401)
        request.state.client_id = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return await call_next(request)



    async def call_team(goal, *, context='', constraints=(), task_id=None, deadline=None,
                        calls_used=0, participation='joint', checks=None, output_format='text', task_context=None):
        if task_context is not None:
            task_context.ensure_active()
        if deadline is not None and time.monotonic() >= deadline:
            return TeamResult('blocked', '', (), reason='task_expired', calls=calls_used, participation=participation)
        if app.state.gate.locked():
            return TeamResult('blocked', '', (), calls_used, 'busy', participation=participation)
        try:
            local_key = GATEWAY_KEY.read_text().strip()
            peer_key = DEEPSEEK_KEY.read_text().strip() if participation != 'local' else ''
            if not local_key or (participation != 'local' and not peer_key):
                raise OSError('key unavailable')
        except (OSError, UnicodeError):
            return TeamResult('blocked', '', (), calls_used, 'provider_unavailable', participation=participation)
        if checks is None:
            checks = literal_checks(goal) if not context else ()
        await app.state.gate.acquire()
        runner = asyncio.current_task()
        try:
            if task_context is not None:
                task_context.bind_runner(runner)
            if deadline is not None and time.monotonic() >= deadline:
                return TeamResult('blocked', '', (), reason='task_expired', calls=calls_used, participation=participation)
            result = await team_work.collaborate(
                app.state.client, goal, local_key, peer_key, planner=planner,
                allow_external=participation != 'local', context=context, constraints=constraints,
                task_id=task_id or uuid.uuid4().hex, deadline=deadline, calls_used=calls_used,
                participation=participation, output_format=output_format, checks=checks,
            )
            if task_context is not None:
                task_context.ensure_active()
            return result
        finally:
            app.state.gate.release()
            if task_context is not None:
                task_context.release_runner(runner)

    async def propose_project(goal, snapshot, *, task_id, deadline, calls_used, participation):
        context = json.dumps({'files': snapshot['files']}, ensure_ascii=False)
        return await call_team(
            goal, context=context, task_id=task_id, deadline=deadline, calls_used=calls_used,
            participation=participation, output_format='json',
            constraints=(
                'Предложи исправление по разрешённому снимку. Верни только JSON с полями path, before_hash, old, new.',
                'path — относительный путь из снимка; before_hash — его sha256. old должен встречаться ровно один раз; new — готовая замена.',
                'Не утверждай, что файл уже изменён. Проверки Python относятся к итоговому файлу после предложенной замены.',
            ),
        )

    @app.api_route('/{path:path}', methods=['GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS'])
    async def proxy(request: Request, path: str):
        request_started = time.monotonic()
        legacy_task = None
        body = None
        if request.method == 'POST':
            if request.scope.get('query_string'):
                return error('Удалите параметры из адреса запроса.', 'invalid_request', 400)
            try:
                incoming = json.loads(await request.body())
                original, turn = projects.split_turn(incoming)
                parsed, text = validate_chat(original)
                bound_text_consent = False
                reply = _project_input(text).casefold().rstrip('.!')
                consent_reply = not turn and reply in {
                    'разрешаю', 'разрешаю передачу текста', 'разрешаю передачу фрагментов', 'отмена', 'отказ', 'не разрешаю',
                }
                if consent_reply:
                    try:
                        _, _, bound_task = _consent_binding(original['messages'], app.state.consents)
                    except ValueError:
                        pass
                    else:
                        bound_text_consent = bound_task is not None and bound_task.consent_purpose == 'text'
                project_task = not bound_text_consent and projects.handles_task(incoming, text, turn, store=app.state.project_tasks, client_id=request.state.client_id)
                if project_task and consent_reply and len(original['messages']) > 1:
                    current = app.state.project_tasks.current(request.state.client_id)
                    warning = original['messages'][-2]
                    if current is not None and not (
                        isinstance(warning, dict) and warning.get('role') == 'assistant'
                        and ((not warning.get('tool_calls') and warning.get('content') == current.prompt)
                             or (current.pending is not None and warning.get('tool_calls') == [current.pending['call']]))
                    ):
                        rejected = projects._project_reply(
                            current, 'Нет действующего подтверждения. Повторите исходную задачу.',
                            'blocked', 'invalid_confirmation',
                        )
                        return await local_completion(
                            lambda: asyncio.sleep(0, result=rejected.message), parsed['stream'],
                            metadata={'zeuscode_status': rejected.status},
                        )
                if not project_task and not turn and reply in {'отмена', 'отказ', 'не разрешаю'}:
                    revoked = _cancel_legacy(app.state, incoming.get('messages', []))
                    notice = 'Проектная задача отменена. Дальнейшее чтение и передача остановлены.' if revoked else 'Нет активной проектной задачи для отмены.'
                    return await local_completion(lambda: asyncio.sleep(0, result=notice), parsed['stream'])
                if project_task:
                    status_info = {}

                    async def project_result():
                        result = await projects.handle_task(
                            incoming, text, turn, store=app.state.project_tasks,
                            client_id=request.state.client_id, propose=propose_project,
                            participation=task_participation(text), started=request_started,
                        )
                        if result is None:
                            raise ValueError("Project task lost its active state")
                        status_info["zeuscode_status"] = result.status
                        return result.message

                    return await local_completion(project_result, parsed["stream"], metadata=status_info)
                text = _project_input(text)
                selected_participation = task_participation(text)
                parsed['messages'][-1]['content'] = text
                if re.fullmatch(r'(?:исследуй|изучи|проверь) сервер (?:ssh-captcha-deploy|quicon)', text, re.I):
                    text = projects.SERVER_COMMAND
                text = _project_text(text)
                reply = text.casefold().rstrip('.!')
                share_approved = False
                if turn:
                    legacy_task = None
                    legacy_task = projects.pending_task(app.state.pending, turn)
                local_read = reply == 'прочитай'
                if local_read:
                    approved = _approved_read(app.state, original['messages'], turn)
                    if approved is None:
                        return await local_completion(lambda: asyncio.sleep(0, result='Нет действующего предложения чтения. Повторите исходную задачу.'), parsed['stream'])
                    text, approved_task = approved
                    if legacy_task is not None and legacy_task is not approved_task:
                        raise ValueError('Подтверждение относится к другой проектной задаче.')
                    legacy_task = approved_task
                    legacy_task.select_participation('local')
                    selected_participation = 'local'
                if reply in ('разрешаю', 'разрешаю передачу фрагментов', 'разрешаю передачу текста', 'отмена', 'отказ', 'не разрешаю'):
                    try:
                        text, legacy_task = _consent_reply(original['messages'], app.state.consents, turn, task_context=legacy_task)
                        selected_participation = legacy_task.participation or task_participation(text)
                        share_approved = reply.startswith("разрешаю")
                    except ValueError:
                        if turn:
                            raise
                        notice = 'Нет действующего подтверждения. Повторите исходную задачу.'
                    else:
                        notice = None if reply.startswith('разрешаю') else 'Отменено. Фрагменты не отправлены.'
                    if notice:
                        return await local_completion(lambda: asyncio.sleep(0, result=notice), parsed['stream'])
                parsed['messages'][-1]['content'] = text
                text_approved = share_approved and legacy_task is not None and legacy_task.consent_purpose == 'text'
                project = None if text_approved else _project_request(text)
                if project and legacy_task is None:
                    legacy_task = LegacyTask.start(request_started)
                if legacy_task is not None:
                    legacy_task.ensure_active()
                    if legacy_task.participation is None:
                        legacy_task.select_participation(selected_participation)
                    selected_participation = legacy_task.participation
                if turn and not project:
                    raise ValueError('Нет активного запроса чтения.')
                rows = projects.consume(app.state.pending, turn, text) if turn else None
            except (json.JSONDecodeError, UnicodeError, TypeError, RecursionError):
                return error('Не удалось прочитать запрос. Отправьте корректный текст.', 'invalid_request', 400)
            except ValueError as exc:
                return error(str(exc), 'invalid_request', 400)
            failure = None

            async def summary():
                return failure or projects.report(rows)
            if text == projects.SERVER_COMMAND and turn:
                response = await local_completion(lambda: asyncio.sleep(0, result=humanize.server_report(rows)), parsed['stream'])
                return response

            note = app.state.notes.handle(text) if not project and not text_approved else None
            if note is not None:
                response = await local_completion(lambda: asyncio.sleep(0, result=note), parsed['stream'])
                return response
            if not project and not turn and not text_approved and (task := _free_task(text)):
                try:
                    suggestion = await _suggest_read(app.state, task, parsed, task_context=LegacyTask.start(request_started))
                except ValueError as exc:
                    return error(str(exc), 'invalid_request', 400)
                return await local_completion(lambda: asyncio.sleep(0, result=suggestion), parsed['stream'])
            if not project and re.fullmatch(r'(?:(?:расскажи[, ]+)?(?:что|ч[её])\s+(?:ты\s+)?(?:можешь|умеешь)|какие у тебя возможности)[?!. ]*', text, re.I):
                failure = CAPABILITIES + ACCESS
            elif project and not turn:
                if not projects.can_read(incoming):
                    failure = 'OMP не предоставил доступный инструмент bash для чтения проекта.'
                    return await local_completion(summary, parsed["stream"])
                if selected_participation != "local" and projects.review_requested(text) and not share_approved:
                    try:
                        failure = app.state.consents.issue(text, task=legacy_task, original=_project_input(user_text(original)))
                    except ValueError as exc:
                        return error(str(exc), 'invalid_request', 400)
                    response = await local_completion(summary, parsed['stream'])
                    return response
                try:
                    action = projects.issue(app.state.pending, incoming, project[1], text, task=legacy_task)
                except ValueError as exc:
                    return error(str(exc), 'invalid_request', 400)
                if action is not None:
                    return await local_completion(lambda: asyncio.sleep(0, action), parsed["stream"])
                failure = 'OMP не предоставил доступный инструмент bash для чтения проекта.'
            elif not project and not text_approved and '/Users/' in text:
                failure = 'Не получил список файлов: укажите одну папку на рабочем столе и команду «исследуй проект».'
            elif turn and not rows:
                failure = 'OMP вернул пустой или неполный результат чтения проекта.'
            if failure:
                response = await local_completion(summary, parsed['stream'])
                return response
            try:
                topic = task_route(parsed, allow_private=bool(rows) or text_approved)
            except ValueError as exc:
                return error(str(exc), "invalid_request", 400)
            if rows and projects.review_requested(text):
                if selected_participation != 'local' and not share_approved and not project_overview.allows_peer(text):
                    return error("Не подтверждена передача фрагментов.", "invalid_request", 400)
                if len(rows) < 8 and not rows[-1].get("truncated", False) and rows[-1]["page"] + 1 < rows[-1]["total"]:
                    try:
                        action = projects.issue(app.state.pending, incoming, project[1], text, pages=rows, task=legacy_task)
                    except ValueError as exc:
                        return error(str(exc), 'invalid_request', 400)
                    if action is not None:
                        return await local_completion(lambda: asyncio.sleep(0, action), parsed["stream"])
                    failure = "Клиент не предоставил инструмент чтения следующего блока."
                    return await local_completion(summary, parsed["stream"])
                goal = text.partition(" ")[2]
                selected = project_overview.select_rows(rows)
                evidence = project_analysis.prepare_evidence(selected)
                scope = {"pages_read": len(rows), "pages_total": rows[0]["total"], "snippets": len(evidence)}
                context = json.dumps({"evidence": evidence, "scope": scope}, ensure_ascii=False)
                references = Check(id="project_references", kind="references",
                                   payload={"source": "request_context"}, origin="independent")
                status_info = {}

                async def review():
                    result = await call_team(
                        goal, context=context, participation=selected_participation, output_format="json",
                        checks=(references,),
                        task_id=legacy_task.task_id, deadline=legacy_task.deadline, calls_used=legacy_task.calls_used,
                        task_context=legacy_task,
                        constraints=(project_analysis._ANALYSIS_GUIDANCE,
                                     'Верни JSON {"findings":[{"id":1,"quote":"точная подстрока code","finding":"вывод по-русски"}]}. '
                                     'От 1 до 4 наблюдений. Только id из evidence, без путей и номеров строк.'),
                    )
                    status_info["zeuscode_status"] = team_status(result)
                    if not result.answer:
                        return team_text(result)
                    digest = hashlib.sha256(result.answer.encode()).hexdigest()
                    try:
                        if result.status != "unverified" or not any(
                            item.check_id == references.id and item.origin == references.origin
                            and item.artifact_sha256 == digest and item.status == "passed"
                            and item.check_sha256 == references.fingerprint
                            for item in result.evidence
                        ):
                            raise ValueError("Missing citation evidence")
                        findings = project_analysis.validate_findings(check_runtime.loads(result.answer), evidence)
                    except (ValueError, TypeError, RecursionError):
                        status_info["zeuscode_status"].update(status="failed", reason="project_reference_mismatch")
                        return "Не удалось подтвердить ссылки на прочитанный код."
                    return (project_analysis.render_findings(findings, selected)
                            + f"\nВыборка: {len(evidence)} фрагментов, блоков: {len(rows)} из {scope['pages_total']}. "
                              "Проверены цитаты, а не выводы. Код не запускался.")

                return await local_completion(review, parsed["stream"], metadata=status_info)
            structure_report = None
            if rows:
                structure_report = projects.report(rows)
                if not _structure_advice_requested(text) or app.state.gate.locked():
                    return await local_completion(lambda: asyncio.sleep(0, result=structure_report), parsed['stream'])
                topic = projects.advice(rows)
            if topic is None:
                if (selected_participation == 'joint' and legacy_task is None and not project and not turn
                        and not re.fullmatch(r'(?:(?:агент|авто)\s*[: ]\s*)*(?:да|нет|ок|хорошо|согласен|разрешаю(?: передачу (?:текста|фрагментов))?|отмена|отказ|не разрешаю)[.!?]*', text, re.I)
                        and not re.match(r'(?:(?:агент|авто)\s*[: ]\s*)*(?:исследуй|изучи|проанализируй|разбери)\s+проект\b', text, re.I)):
                    try:
                        legacy_task = LegacyTask.start(request_started, consent_purpose='text')
                        legacy_task.select_participation('joint')
                        prompt = app.state.consents.issue(text, task=legacy_task, original=_project_input(user_text(original)))
                    except ValueError as exc:
                        return error(str(exc), 'invalid_request', 400)
                    return await local_completion(
                        lambda: asyncio.sleep(0, result=prompt), parsed['stream'],
                        metadata={'zeuscode_status': team_status(TeamResult(
                            'needs_confirmation', prompt, (), 0, reason='text_share', participation='joint',
                        ))},
                    )
                return error("Укажите задачу без ключей и приватного контекста либо явно выберите Qwen.",
                             "invalid_request", 400)
            status_info = {}

            async def answer():
                result = await call_team(
                    topic, participation=selected_participation,
                    task_id=legacy_task.task_id if legacy_task is not None else None,
                    deadline=legacy_task.deadline if legacy_task is not None else request_started + 600,
                    calls_used=legacy_task.calls_used if legacy_task is not None else 0,
                    task_context=legacy_task,
                    output_format=task_output_format(topic),
                    constraints=("Не заявляй чтение, запуск или изменение файлов без фактических подтверждений.",),
                )
                status_info["zeuscode_status"] = team_status(result)
                answer_text = team_text(result)
                return structure_report + '\n' + answer_text if structure_report is not None else answer_text

            return await local_completion(answer, parsed["stream"], metadata=status_info)
        return await forward(request, app.state.client, body)

    return app


from .hermes_bridge import plan

app = create_app(planner=plan)
