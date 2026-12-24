"""One fixed local reader. Neither model supplies commands or filenames."""
import json
import re
import time
import uuid
from collections import Counter

import asyncio
import base64
import posixpath
from dataclasses import dataclass, field

from . import project_replace as _actions
from .project_consent import LegacyTask


ROOT = re.compile(r'(/Users/money/Desktop/[a-zA-Z0-9_А-Яа-яЁё][a-zA-Z0-9_А-Яа-яЁё.-]{0,95})/?\s+((?:исследуй|изучи|проанализируй|разбери|покажи структуру)\b[^/\n]{0,300})', re.I)
READER = '/opt/homebrew/bin/python3 -ISB /Users/money/.local/share/zeuscode-combo/zeuscode_combo/project_scan.py'
EMPTY = 'Не получил список файлов. Проверьте доступ к папке и разрешение на локальное чтение в OMP.'


def split_turn(body):
    messages = body.get('messages') if isinstance(body, dict) else None
    if (isinstance(messages, list) and len(messages) >= 3 and isinstance(messages[-1], dict)
            and messages[-1].get('role') == 'tool' and isinstance(messages[-2], dict)
            and messages[-2].get('role') == 'assistant'):
        end = len(messages) - 2
        while end >= 3 and all(isinstance(m, dict) for m in messages[end-2:end]) and messages[end-1].get('role') == 'tool' and messages[end-2].get('role') == 'assistant':
            end -= 2
        return dict(body, messages=messages[:end]), messages[-2:]
    return body, None




SERVER_COMMAND = '/Users/money/Desktop/ssh-captcha-deploy исследуй сервер'




def can_read(incoming):
    tools = incoming.get('tools')
    if (not isinstance(tools, list) or incoming.get('tool_choice', 'auto') not in ('auto', 'required')
            or not any(isinstance(t, dict) and t.get('type') == 'function'
                       and isinstance(t.get('function'), dict) and t['function'].get('name') == 'bash' for t in tools)):
        return False
    return True


def issue(pending, incoming, root, text, pages=(), *, task: LegacyTask):
    task.ensure_active()
    if not can_read(incoming):
        return None
    now = time.monotonic()
    for key in list(pending):
        if pending[key][0] <= now:
            del pending[key]
    if len(pending) >= 128:
        return None
    nonce = uuid.uuid4().hex
    key = 'call_' + nonce[:24]
    args = {'i': 'Читаю структуру проекта', 'command': f'{READER} {root} {nonce}'}
    if text == SERVER_COMMAND:
        args = {'i': 'Читаю два модуля API по SSH',
                'command': READER.replace('project_scan.py', 'server_review.py') + ' ' + nonce}
    elif review_requested(text):
        args['command'] += f' page{first_page(text) + len(pages)}'
    pending[key] = (min(now + 180, task.deadline), text, args, nonce, pages, task)
    call = {'id': key, 'type': 'function', 'function': {'name': 'bash', 'arguments': json.dumps(args, ensure_ascii=False)}}
    return {"role": "assistant", "content": None, "tool_calls": [call]}


def task_from_message(pending, message):
    if not isinstance(message, dict) or message.get("role") != "assistant":
        return None
    calls = message.get("tool_calls")
    if not isinstance(calls, list):
        return None
    for call in calls:
        try:
            item = pending.get(call["id"])
            fn = call["function"]
            if item and len(item) in (6, 7) and fn["name"] == "bash" and json.loads(fn["arguments"]) == item[2]:
                return item[5]
        except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
            continue
    return None


def revoke_pending(pending, task):
    for key, entry in list(pending.items()):
        if len(entry) in (6, 7) and entry[5] is task:
            del pending[key]


def pending_task(pending, turn) -> LegacyTask:
    try:
        assistant, tool = turn
        key = tool.get("tool_call_id")
        item = pending.get(key) if isinstance(key, str) else None
        if not item or len(item) != 6 or item[0] <= time.monotonic():
            raise ValueError("Нет активного запроса чтения.")
        call, = assistant["tool_calls"]
        fn = call["function"]
        if assistant.get("role") != "assistant" or tool.get("role") != "tool" or call["id"] != key or fn["name"] != "bash" or json.loads(fn["arguments"]) != item[2]:
            raise ValueError("Некорректный результат чтения.")
        task = item[5]
        task.ensure_active()
        return task
    except (AttributeError, KeyError, TypeError, RecursionError):
        raise ValueError("Некорректный результат чтения.") from None


def consume(pending, turn, text):
    pending_task(pending, turn)
    assistant, tool = turn
    key = tool.get('tool_call_id')
    item = pending.get(key) if isinstance(key, str) else None
    if not item or item[0] <= time.monotonic() or item[1] != text:
        raise ValueError('Нет активного запроса чтения.')
    try:
        call, = assistant['tool_calls']
        fn = call['function']
        if (call['id'] != key or fn['name'] != 'bash' or json.loads(fn['arguments']) != item[2]):
            raise ValueError
        # A consumed call cannot run again, but still identifies cancellation.
        pending[key] = (item[5].deadline, *item[1:], True)
        content = tool['content']
        if isinstance(content, list):
            block, = content
            content = block['text'] if block['type'] == 'text' else ''
        if text == SERVER_COMMAND:
            if isinstance(content, str):
                content = re.sub(
                    r'\n{1,3}(?:Wall time: [0-9]+(?:\.[0-9]+)? seconds|'
                    r'\[Wall: [0-9]+(?:\.[0-9]+)?s \| Timeout: [0-9]+s\])\s*\Z', '', content)
            receipt = re.fullmatch(r'ZSERVER:' + item[3] + r':(\[[0-9, ]{0,80}\]):END', content.strip()) if isinstance(content, str) else None
            if not receipt:
                return []
            values = json.loads(receipt[1])
            if len(values) not in (6, 8) or not all(type(v) is int and 0 <= v <= 2097152 for v in values):
                return []
            if any(values[i+1] > values[i] or bool(values[i+1]) != bool(values[i+2]) for i in (0, 3)):
                return []
            return values
        if not isinstance(content, str) or len(content) > 20000:
            return []
        data = content.partition('ZSCAN:' + item[3] + ':')[2]
        raw, end, _ = data.partition(':END')
        if not end:
            return []
        rows = json.loads(raw)
        if review_requested(text):
            pages = item[4]
            if (not isinstance(rows, dict) or len(raw.encode()) > 12000
                    or not all(type(rows.get(k)) is int for k in ('page', 'total', 'files'))
                    or rows['page'] != first_page(text) + len(pages)
                    or not 0 <= rows['page'] < rows['total'] or rows['files'] < 1
                    or not isinstance(rows.get('rows'), list) or not rows['rows']):
                return []
            if pages and any(pages[0][k] != rows[k] for k in ('total', 'files')):
                raise ValueError('Проект изменился во время чтения.')
            page = rows
            rows = page['rows']
            for row in rows:
                if (not isinstance(row, dict) or set(row) != {'path', 'line', 'code'}
                        or not re.fullmatch(r'(?:[\w-][\w.-]*/)*[\w-][\w.-]*\.py', row['path'])
                        or type(row['line']) is not int or row['line'] < 1
                        or not isinstance(row['code'], str) or not row['code'].strip()
                        or len(row['code'].encode()) > 600 or re.search(r'''["'#`]|\b(?:password|secret|token|apikey)\b''', row['code'], re.I)):
                    return []
            return (*pages, page)
        if (not isinstance(rows, list) or sum(len(s.encode()) for s in rows) > 8500
                or not all(re.fullmatch(r'[\w][\w./ -]*: ?\d+[\w .:-]*', s) and '..' not in s for s in rows)):
            return []
        return rows
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        raise ValueError('Некорректный результат чтения.') from None


def report(rows):
    if not rows:
        return EMPTY
    files = {s.split(':')[0] for s in rows}
    return (f'В выборке файлов: {len(files)}. Это обзор структуры, не полная проверка. Код не запускался.\n\n'
            + '```text\n' + '\n'.join(rows) + '\n```')


def advice(rows):
    # Only numerical structure, never local identifiers, paths, or raw tool output.
    counts = Counter(s.split(':')[0] for s in rows)
    return ('Для статического обзора проекта выбери до трёх приоритетных файлов по плотности объявлений и импортов. '
            'Ответь только JSON-массивом номеров файлов от 1. Число записей по файлам: ' + str(list(counts.values())[:100]))


def prioritized(rows, answer):
    files = list(dict.fromkeys(s.split(':')[0] for s in rows))
    match = re.search(r'\[\s*\d+(?:\s*,\s*\d+){0,2}\s*\]', answer)
    if match:
        indices = json.loads(match[0])
        if all(1 <= i <= min(100, len(files)) for i in indices):
            return 'Qwen + DeepSeek рекомендуют начать с: ' + ', '.join(files[i-1] for i in dict.fromkeys(indices)) + '.\n\n' + report(rows)
    return 'Советник не дал проверяемого выбора файлов.\n\n' + report(rows)


def review_requested(text):
    # Only an explicit structure request should return the symbol listing.
    action = ' '.join(text.split()).partition(' ')[2]
    intent = re.search(r'\b(исследуй|изучи|разбери|проанализируй|покажи структуру)\b', action, re.I)
    return bool(intent and intent[1].casefold() != 'покажи структуру')


def first_page(text):
    match = re.search(r'\bблок ([1-9]\d{0,5})\b', text, re.I)
    return int(match[1]) - 1 if match else 0


@dataclass(frozen=True)
class ProjectReply:
    message: dict
    status: dict


@dataclass
class _ProjectTask:
    id: str
    client_id: str
    goal: str
    root: str
    path: str
    participation: str
    deadline: float
    state: str = "awaiting_read_consent"
    token: str = ""
    prompt: str = ""
    read_grant: bool = False
    sharing_grant: bool = False
    snapshot: dict | None = None
    proposal: dict | None = None
    write_grant: dict | None = None
    pending: dict | None = None
    receipts: list = field(default_factory=list)
    calls_used: int = 0
    cancelled: bool = False
    provider_task: object = None


@dataclass
class ProjectStore:
    tasks: dict = field(default_factory=dict)
    active: dict = field(default_factory=dict)

    def current(self, client_id):
        return self.tasks.get(self.active.get(client_id))

    def add(self, task):
        for key, old in list(self.tasks.items()):
            if old.deadline <= time.monotonic() and old.pending is None and old.provider_task is None:
                del self.tasks[key]
                if self.active.get(old.client_id) == key:
                    del self.active[old.client_id]
        if len(self.tasks) >= 128:
            raise ValueError("Слишком много незавершённых проектных задач.")
        self.tasks[task.id] = task
        self.active[task.client_id] = task.id


def _project_reply(task, content, status=None, reason=""):
    return ProjectReply(
        {"role": "assistant", "content": content},
        {"identity": "ЗЕВСКОД", "status": status or task.state, "reason": reason,
         "calls": task.calls_used, "participation": task.participation},
    )


def _ask_project(task, state, description, command):
    task.state = state
    task.token = uuid.uuid4().hex
    task.prompt = f"{description}\nДля согласия: {command} {task.token}. Для отказа: Отказ."
    return _project_reply(task, task.prompt, "needs_confirmation", state)


def _project_target(text):
    if not isinstance(text, str) or not re.search(r"исправ|почин|измени|замени|fix\b|repair\b", text, re.I):
        return None
    match = re.search(re.escape(_actions.BASE) + r"/[A-Za-z0-9_./-]+", text)
    if not match:
        return None
    target = match.group().rstrip(".")
    if posixpath.splitext(target)[1] in {".py", ".txt", ".md"}:
        root, path = posixpath.split(target)
    else:
        root = target
        request = text.replace(target, "")
        explicit = re.findall(r"\b(?:исправ\w*|почин\w*|измени|замени|fix|repair)\s+(?:файл\s+)?([A-Za-z0-9_./-]+\.(?:py|txt|md))(?!\w)", request, re.I)
        names = set(explicit or re.findall(r"(?<![\w/])([A-Za-z0-9_./-]+\.(?:py|txt|md))(?!\w)", request))
        if len(names) != 1:
            raise ValueError("Укажите один файл для исправления внутри названного проекта.")
        path, = names
    _actions.validate_target(root, path)
    return root, path


def _has_bash(incoming):
    tools = incoming.get("tools")
    return (isinstance(tools, list) and incoming.get("tool_choice", "auto") in ("auto", "required")
            and any(isinstance(tool, dict) and tool.get("type") == "function"
                    and isinstance(tool.get("function"), dict) and tool["function"].get("name") == "bash" for tool in tools))


def _request_action(task, incoming, kind):
    if not task.read_grant or time.monotonic() >= task.deadline:
        task.state = "failed"
        return _project_reply(task, "Срок разрешения истёк. Повторите задачу.", "blocked", "expired")
    if not _has_bash(incoming):
        applied = any(receipt["status"] == "applied" for receipt in task.receipts)
        task.state = "applied_unverified" if applied else "failed"
        content = "Запись подтверждена квитанцией, но отдельное чтение недоступно: клиент не предоставил bash." if applied else "Клиент не предоставил разрешённый инструмент bash. Файлы не изменены."
        return _project_reply(task, content, "applied_unverified" if applied else "blocked", "tool_unavailable")
    expected = ""
    patch = task.proposal if kind in {"preview", "write"} else None
    if patch is not None:
        expected = patch["before_hash"]
    elif kind == "verify":
        expected = task.proposal["result_hash"]
    action = {"version": 1, "task_id": task.id, "action_id": uuid.uuid4().hex,
              "nonce": uuid.uuid4().hex, "kind": kind, "root": task.root, "path": task.path,
              "expected_hash": expected, "patch": patch,
              "grant": task.write_grant if kind == "write" else None}
    _actions.validate_action(action, {kind})
    if kind == "write":
        _actions._check_grant(action)
    payload = base64.urlsafe_b64encode(json.dumps(action, ensure_ascii=False, separators=(",", ":")).encode()).decode()
    if kind in {"read", "verify"}:
        command = f"{READER} action {action['nonce']} {payload}"
    else:
        command = f"{READER.replace('project_scan.py', 'project_replace.py')} {action['nonce']} {payload}"
    args = {"i": "Проверка разрешённого файла" if kind != "write" else "Запись согласованного исправления", "command": command}
    call = {"id": "call_zeus_project_" + action["action_id"], "type": "function",
            "function": {"name": "bash", "arguments": json.dumps(args, ensure_ascii=False)}}
    task.pending = {"action": action, "call": dict(call, function=dict(call["function"]))}
    task.state = {"read": "reading", "preview": "previewing", "write": "writing", "verify": "verifying"}[kind]
    reply = _project_reply(task, None, "pending", task.state)
    return ProjectReply({"role": "assistant", "content": None, "tool_calls": [call]}, reply.status)


def _receipt_text(content):
    if isinstance(content, list):
        if len(content) != 1 or not isinstance(content[0], dict) or content[0].get("type") != "text":
            raise ValueError("invalid_receipt")
        content = content[0].get("text")
    if not isinstance(content, str) or len(content.encode()) > 4 * _actions.MAX_BYTES:
        raise ValueError("invalid_receipt")
    content = re.sub(r"\n{1,3}(?:Wall time: [0-9.]+ seconds|\[Wall: [0-9.]+s \| Timeout: [0-9]+s\])\s*$", "", content)
    return content.strip()


def _consume_project(task, turn):
    if task.pending is None or not isinstance(turn, (list, tuple)) or len(turn) != 2:
        raise ValueError("unexpected_tool_result")
    assistant, tool = turn
    pending = task.pending
    if not isinstance(assistant, dict) or not isinstance(tool, dict) or assistant.get("role") != "assistant" or tool.get("role") != "tool":
        raise ValueError("invalid_tool_result")
    calls = assistant.get("tool_calls")
    if not isinstance(calls, list) or len(calls) != 1 or not isinstance(calls[0], dict):
        raise ValueError("tool_call_mismatch")
    call = calls[0]
    fn = call.get("function")
    expected_call = pending["call"]
    if (set(call) - {"id", "type", "function", "index"} or call.get("id") != expected_call["id"]
            or call.get("type") != "function" or call.get("index", 0) != 0
            or tool.get("tool_call_id") != expected_call["id"] or not isinstance(fn, dict)
            or set(fn) != {"name", "arguments"} or fn["name"] != "bash"
            or _actions.load_json(fn["arguments"]) != _actions.load_json(expected_call["function"]["arguments"])):
        raise ValueError("tool_call_mismatch")
    action = pending["action"]
    prefix = f"ZPROJECT:{action['nonce']}:"
    content = _receipt_text(tool.get("content"))
    if not content.startswith(prefix) or not content.endswith(":END"):
        raise ValueError("invalid_receipt")
    result = _actions.load_json(content[len(prefix):-4])
    expected_keys = set(_actions.receipt(action, ""))
    if not isinstance(result, dict) or set(result) != expected_keys:
        raise ValueError("invalid_receipt")
    if type(result["version"]) is not int or result["version"] != 1 or any(result[key] != action[key] for key in ("task_id", "action_id", "nonce", "kind", "root", "path")):
        raise ValueError("receipt_mismatch")
    if any(not isinstance(result[key], str) for key in ("status", "before_hash", "after_hash", "proposal_hash", "backup_path", "error")) or not isinstance(result["files"], list):
        raise ValueError("invalid_receipt")
    expected_proposal = _actions.proposal_hash(task.root, action["patch"]) if action["patch"] is not None else ""
    if result["proposal_hash"] != expected_proposal:
        raise ValueError("proposal_mismatch")
    if result["status"] == "error":
        if result["error"] not in {"stale_file", "action_failed"} or result["files"] or result["before_hash"] or result["after_hash"] or result["backup_path"]:
            raise ValueError("invalid_error_receipt")
    else:
        expected_status = {"read": "snapshot", "preview": "preview", "write": "applied", "verify": "readback"}[action["kind"]]
        if result["status"] != expected_status or result["error"]:
            raise ValueError("unexpected_receipt_status")
        if not _actions.HASH.fullmatch(result["before_hash"]) or not _actions.HASH.fullmatch(result["after_hash"]):
            raise ValueError("invalid_receipt_hash")
        if action["kind"] == "read":
            if len(result["files"]) != 1:
                raise ValueError("invalid_snapshot")
            file, = result["files"]
            if not isinstance(file, dict) or set(file) != {"path", "content", "sha256"} or file["path"] != task.path or not isinstance(file["content"], str):
                raise ValueError("invalid_snapshot")
            data = file["content"].encode("utf-8")
            if len(data) > 8500 or "\x00" in file["content"] or re.search(r"\b(?:password|passwd|secret|token|apikey|private_key|api_key)\b", file["content"], re.I):
                raise ValueError("unsafe_snapshot")
            if _actions._digest(data) != file["sha256"] or file["sha256"] != result["before_hash"] or result["after_hash"] != file["sha256"]:
                raise ValueError("snapshot_hash_mismatch")
        elif result["files"] or result["before_hash"] != action["expected_hash"]:
            raise ValueError("receipt_hash_mismatch")
        if action["kind"] in {"preview", "write"} and result["after_hash"] != task.proposal["result_hash"]:
            raise ValueError("receipt_hash_mismatch")
        if action["kind"] == "verify" and result["after_hash"] != action["expected_hash"]:
            raise ValueError("receipt_hash_mismatch")
        expected_backup = task.path + ".bak_" + action["grant"]["id"] if action["kind"] == "write" else ""
        if result["backup_path"] != expected_backup:
            raise ValueError("backup_mismatch")
    task.pending = None
    task.receipts.append(result)
    return action["kind"], result


def _confirmed(task, incoming, text, command):
    answer = text.strip().rstrip(".! ").casefold()
    if answer == f"{command} {task.token}".casefold():
        return True
    messages = incoming.get("messages", [])
    return (answer == "разрешаю" and isinstance(messages, list) and len(messages) >= 2
            and isinstance(messages[-2], dict) and messages[-2].get("role") == "assistant"
            and messages[-2].get("content") == task.prompt)


async def _prepare_project(task, incoming, propose, store):
    if time.monotonic() >= task.deadline or task.calls_used >= 8:
        task.state = "failed"
        return _project_reply(task, "Исчерпан срок или лимит совместной задачи.", "blocked", "budget_exhausted")
    if task.participation != "local" and not task.sharing_grant:
        raise ValueError("missing_sharing_consent")
    task.state = "proposing"
    snapshot = {"files": [dict(file) for file in task.snapshot["files"]]}
    task.provider_task = asyncio.create_task(propose(
        task.goal.replace(task.root, "<project>"), snapshot, task_id=task.id,
        deadline=task.deadline, calls_used=task.calls_used, participation=task.participation,
    ))
    try:
        result = await task.provider_task
    except asyncio.CancelledError:
        task.cancelled = True
        task.state = "cancelled"
        return _project_reply(task, "Подготовка исправления отменена. Записи не было.", "cancelled", "cancelled")
    except Exception:
        task.state = "failed"
        return _project_reply(task, "Совместная подготовка исправления завершилась ошибкой. Записи не было.", "blocked", "proposal_failed")
    finally:
        task.provider_task = None
    superseded = store.current(task.client_id) is not task or task.state != "proposing"
    if task.cancelled or superseded or time.monotonic() >= task.deadline:
        task.state = "cancelled" if task.cancelled or superseded else "failed"
        return _project_reply(task, "Подготовка остановлена. Записи не было.", task.state, "superseded_or_cancelled" if task.cancelled or superseded else "expired")
    if type(result.calls) is not int or not task.calls_used <= result.calls <= 8:
        task.state = "failed"
        return _project_reply(task, "Некорректный счётчик совместной задачи.", "blocked", "invalid_budget")
    task.calls_used = result.calls
    if result.status not in {"verified", "unverified"}:
        task.state = "failed"
        return _project_reply(task, "Совместная работа не согласовала допустимое исправление. Записи не было.", result.status, "proposal_not_accepted")
    try:
        patch = _actions.load_json(result.answer)
        if not isinstance(patch, dict) or set(patch) != {"path", "before_hash", "old", "new"} or not all(isinstance(value, str) for value in patch.values()):
            raise ValueError("invalid_patch")
        file, = task.snapshot["files"]
        if patch["path"] != task.path or patch["before_hash"] != file["sha256"] or not patch["old"] or file["content"].count(patch["old"]) != 1 or patch["old"] == patch["new"]:
            raise ValueError("snapshot_mismatch")
        content = file["content"].replace(patch["old"], patch["new"], 1)
        if len(content.encode()) > _actions.MAX_BYTES or len(patch["new"].encode()) > _actions.MAX_BYTES:
            raise ValueError("patch_too_large")
        patch["result_hash"] = _actions._digest(content.encode("utf-8"))
        task.proposal = patch
    except (ValueError, TypeError, RecursionError):
        task.state = "failed"
        return _project_reply(task, "Предложение не соответствует прочитанному файлу. Записи не было.", "blocked", "invalid_patch")
    return _request_action(task, incoming, "preview")


def _is_project_turn(turn):
    return (isinstance(turn, (tuple, list)) and len(turn) == 2 and isinstance(turn[1], dict)
            and isinstance(turn[1].get("tool_call_id"), str)
            and turn[1]["tool_call_id"].startswith("call_zeus_project_"))


def handles_task(incoming, text, turn, *, store, client_id) -> bool:
    """Pure routing predicate; no filesystem access, model calls, or mutations."""
    if _is_project_turn(turn):
        return True
    task = store.current(client_id)
    answer = text.strip().rstrip(".! ").casefold() if isinstance(text, str) else ""
    if task is not None and not turn and (answer in {"отмена", "отказ", "не разрешаю"}
                                         or answer.startswith("разрешаю") or answer.startswith("применить")):
        return True
    try:
        return _project_target(text) is not None
    except ValueError:
        return True


async def handle_task(incoming: dict, text: str, turn, *, store: ProjectStore, client_id: str,
                      propose, participation: str = "joint", started: float | None = None) -> ProjectReply | None:
    if not handles_task(incoming, text, turn, store=store, client_id=client_id):
        return None
    task = store.current(client_id)
    answer = text.strip().rstrip(".! ").casefold() if isinstance(text, str) else ""
    if task is not None and answer in {"отмена", "отказ", "не разрешаю"} and not turn:
        task.cancelled = True
        task.token = ""
        task.write_grant = None
        if task.provider_task is not None:
            task.provider_task.cancel()
        uncertain = task.pending is not None and task.pending["action"]["kind"] in {"write", "verify"}
        applied = any(receipt["status"] == "applied" for receipt in task.receipts)
        task.state = "unknown" if uncertain else ("applied_unverified" if applied else "cancelled")
        if not uncertain:
            task.pending = None
        content = "Отмена принята. Начатая запись могла завершиться; нужен её результат." if uncertain else ("Дальнейшие действия отменены. Уже выполненная запись не отменялась." if applied else "Задача отменена. Записи не было.")
        return _project_reply(task, content, task.state, "cancelled")
    project_turn = _is_project_turn(turn)
    if project_turn and task is None:
        return ProjectReply({"role": "assistant", "content": "Нет действующего проектного действия для этого клиента."}, {"identity": "ЗЕВСКОД", "status": "blocked", "reason": "unexpected_tool_result", "calls": 0, "participation": participation})
    if project_turn and task is not None:
        try:
            kind, receipt = _consume_project(task, turn)
        except (ValueError, TypeError, KeyError, UnicodeError, RecursionError):
            return _project_reply(task, "Результат не соответствует выданному клиентскому действию.", "blocked", "invalid_tool_result")
        if receipt["status"] == "error":
            task.state = "stale" if receipt["error"] == "stale_file" else ("unknown" if kind == "write" else "failed")
            task.write_grant = None
            return _project_reply(task, "Файл изменился. Нужны новое чтение, предложение и согласие." if task.state == "stale" else "Действие не подтверждено; успешная запись не заявляется.", task.state, receipt["error"])
        if task.cancelled or time.monotonic() >= task.deadline:
            task.state = "applied_unverified" if kind in {"write", "verify"} else "cancelled"
            return _project_reply(task, "Получена квитанция записи; поведение не проверено. Дальнейшие действия остановлены." if kind in {"write", "verify"} else "Задача остановлена без записи.", task.state, "stopped")
        if kind == "read":
            task.snapshot = {"files": receipt["files"]}
            if task.participation != "local":
                file, = receipt["files"]
                description = f"Файл {task.path} прочитан. Разрешить передачу следующего содержимого участникам совместной работы?\n{file['content']}"
                return _ask_project(task, "awaiting_sharing_consent", description, "Разрешаю передачу")
            return await _prepare_project(task, incoming, propose, store)
        if kind == "preview":
            patch = task.proposal
            description = f"Предложено исправление {task.root}/{task.path}.\nСтарый текст:\n{patch['old']}\nНовый текст:\n{patch['new']}\nБудет создана резервная копия рядом."
            return _ask_project(task, "awaiting_write_consent", description, "Применить")
        if kind == "write":
            task.write_grant = None
            return _request_action(task, incoming, "verify")
        task.state = "applied_unverified"
        return _project_reply(task, "Исправление записано; отдельное чтение подтвердило новый хеш. Поведение программы не проверялось.", "applied_unverified", "readback_matches")
    if task is not None and task.state.startswith("awaiting_"):
        command = {"awaiting_read_consent": "Разрешаю чтение", "awaiting_sharing_consent": "Разрешаю передачу", "awaiting_write_consent": "Применить"}[task.state]
        if _confirmed(task, incoming, text, command):
            if time.monotonic() >= task.deadline:
                task.state = "failed"
                return _project_reply(task, "Подтверждение устарело. Повторите задачу.", "blocked", "expired")
            task.token = ""
            if task.state == "awaiting_read_consent":
                task.read_grant = True
                return _request_action(task, incoming, "read")
            if task.state == "awaiting_sharing_consent":
                task.sharing_grant = True
                return await _prepare_project(task, incoming, propose, store)
            task.write_grant = {"id": uuid.uuid4().hex, "task_id": task.id, "root": task.root,
                                "path": task.path, "before_hash": task.proposal["before_hash"],
                                "proposal_hash": _actions.proposal_hash(task.root, task.proposal),
                                "expires_at": time.time() + min(240, max(0, task.deadline - time.monotonic()))}
            return _request_action(task, incoming, "write")
    if task is not None and (answer.startswith("разрешаю") or answer.startswith("применить")):
        return _project_reply(task, "Нет подходящего действующего подтверждения.", "blocked", "invalid_confirmation")
    try:
        target = _project_target(text)
    except ValueError as exc:
        return ProjectReply({"role": "assistant", "content": str(exc)}, {"identity": "ЗЕВСКОД", "status": "needs_clarification", "reason": "invalid_target", "calls": 0, "participation": participation})
    if target is None:
        return None
    if task is not None and (task.pending is not None or (task.provider_task is not None and not task.cancelled)):
        return _project_reply(task, "Сначала завершите или отмените текущее действие проекта.", "blocked", "task_in_progress")
    if participation not in {"joint", "local", "peer"}:
        raise ValueError("invalid_participation")
    root, path = target
    task = _ProjectTask(uuid.uuid4().hex, client_id, text, root, path, participation,
                        (time.monotonic() if started is None else started) + 600)
    store.add(task)
    return _ask_project(task, "awaiting_read_consent", f"Разрешить чтение только файла {path} в проекте {root}? Запись и передача требуют отдельных согласий.", "Разрешаю чтение")
